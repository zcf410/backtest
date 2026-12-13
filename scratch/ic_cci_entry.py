"""
New entry variant: CCI(14) momentum fade on 5-min bars, checked from 12:00 ET
onward. Each side is independent -- if conditions are met on both sides the
same day, both open (becomes a 4-leg condor); if only one triggers, it's a
2-leg credit spread; if neither triggers, no trade that day.

  Signal:  5-min CCI(14) on the underlying (standard typical-price CCI:
           TP=(H+L+C)/3, CCI=(TP-SMA14(TP))/(0.015*MeanAbsDev14(TP))),
           checked at every 5-min bar close from 12:00 ET onward.
           CCI > +100  -> sell a CALL credit spread (fade the up-move)
           CCI < -100  -> sell a PUT  credit spread (fade the down-move)
           Each side triggers at most once per day (first crossing wins);
           if a side already has a position this doesn't re-check it.
  Strike:  short strike at spot +/- 1sigma (ATM straddle price at the
           trigger bar, same EM convention as ic_afternoon_sigma.py),
           long strike = short +/- WIDTH (same width as the current
           strategy: SPX 50pt, QQQ 10pt).
  Exit:    zero-out (<=$0.01) else EOD -- tracked independently per side
           from ITS OWN trigger time (the two sides can trigger at
           different times of day).
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import numpy as np
import pandas as pd
from ic_lib import DB, SYMBOLS, NY, day_opt_frame, load_underlying

WIDTH = {'SPX': 50.0, 'QQQ': 10.0}
ZERO_OUT_THRESH = 0.01
MULT = 100
CCI_PERIOD = 14
CCI_CHECK_START = '12:00'
CCI_HI, CCI_LO = 100.0, -100.0


def resample_5m(day_df):
    agg = day_df.resample('5min').agg({'o': 'first', 'h': 'max', 'l': 'min', 'c': 'last'}).dropna()
    return agg


def compute_cci(bars5, period=CCI_PERIOD):
    tp = (bars5['h'] + bars5['l'] + bars5['c']) / 3.0
    sma = tp.rolling(period).mean()
    mad = tp.rolling(period).apply(lambda x: np.abs(x - x.mean()).mean(), raw=True)
    cci = (tp - sma) / (0.015 * mad)
    return cci


def nearest(df, target):
    return df.iloc[(df.strike - target).abs().argmin()]['strike']


def leg_entry(symbol, side, spot, em, width, calls, puts):
    def px(df, strike):
        r = df.loc[df.strike == strike, 'price']
        return float(r.iloc[0]) if len(r) else None

    if side == 'call':
        short_k = nearest(calls, spot + em)
        long_k = nearest(calls, short_k + width)
        if long_k == short_k:
            return None
        s_px, l_px = px(calls, short_k), px(calls, long_k)
    else:
        short_k = nearest(puts, spot - em)
        long_k = nearest(puts, short_k - width)
        if long_k == short_k:
            return None
        s_px, l_px = px(puts, short_k), px(puts, long_k)
    if None in (s_px, l_px):
        return None
    net_credit = s_px - l_px
    if net_credit <= 0:
        return None
    return dict(short_k=short_k, long_k=long_k, net_credit=net_credit)


def chain_snapshot(odf, ts):
    at = odf[odf.ts >= ts].sort_values('ts').groupby('contract').first().reset_index()
    at = at[['contract', 'right', 'strike', 'c']].rename(columns={'c': 'price'})
    calls = at[at.right == 'C'].sort_values('strike').reset_index(drop=True)
    puts = at[at.right == 'P'].sort_values('strike').reset_index(drop=True)
    return calls, puts


def fetch_path(con, symbol, day, right, short_k, long_k, entry_ts):
    prefix = SYMBOLS[symbol]['opt_prefix']

    def contract_name(r, strike):
        yymmdd = day[2:4] + day[5:7] + day[8:10]
        strike_code = f'{int(round(strike * 1000)):08d}'
        return f'{prefix}{yymmdd}{r}{strike_code}'

    s_c, l_c = contract_name(right, short_k), contract_name(right, long_k)
    fs = pd.read_sql('select ts,c as s from opt_1m where day=? and contract=? and ts>=? order by ts',
                      con, params=(day, s_c, entry_ts))
    fl = pd.read_sql('select ts,c as l from opt_1m where day=? and contract=? and ts>=? order by ts',
                      con, params=(day, l_c, entry_ts))
    if fs.empty or fl.empty:
        return None
    m = pd.merge_asof(fs.sort_values('ts'), fl.sort_values('ts'), on='ts', direction='nearest')
    m['cost'] = m['s'] - m['l']
    return m


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done, n_days_no_trigger = 0, 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            if day_df.empty:
                continue
            bars5 = resample_5m(day_df)
            if bars5.empty:
                continue
            cci = compute_cci(bars5)
            check_bars = bars5[bars5.index.strftime('%H:%M') >= CCI_CHECK_START]
            if check_bars.empty:
                continue

            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue

            triggered = {'call': False, 'put': False}
            day_rows = []
            for t, bar in check_bars.iterrows():
                c = cci.get(t)
                if pd.isna(c):
                    continue
                for side, cond in (('call', c > CCI_HI), ('put', c < CCI_LO)):
                    if triggered[side] or not cond:
                        continue
                    triggered[side] = True
                    entry_ts = int(t.tz_convert('UTC').timestamp() * 1000)
                    calls, puts = chain_snapshot(odf, entry_ts)
                    if calls.empty or puts.empty:
                        continue
                    spot = bar['c']
                    atm_call = calls.iloc[(calls.strike - spot).abs().argmin()]
                    atm_put = puts.iloc[(puts.strike - spot).abs().argmin()]
                    em = atm_call['price'] + atm_put['price']
                    leg = leg_entry(symbol, side, spot, em, WIDTH[symbol], calls, puts)
                    if leg is None:
                        continue
                    right = 'C' if side == 'call' else 'P'
                    m = fetch_path(con, symbol, day, right, leg['short_k'], leg['long_k'], entry_ts)
                    if m is None or m.empty:
                        continue
                    hit = m[m.cost <= ZERO_OUT_THRESH]
                    if len(hit):
                        exit_val, exit_reason = hit.iloc[0]['cost'], 'zero_out'
                    else:
                        exit_val, exit_reason = m.iloc[-1]['cost'], 'eod'
                    pnl_dollar = (leg['net_credit'] - exit_val) * MULT
                    day_rows.append(dict(
                        day=day, symbol=symbol, side=side, trigger_time=t.strftime('%H:%M'),
                        cci=round(c, 1), spot=spot, em=round(em, 2),
                        short_k=leg['short_k'], long_k=leg['long_k'],
                        net_credit=round(leg['net_credit'], 2), exit_val=round(exit_val, 3),
                        exit_reason=exit_reason, pnl_dollar=round(pnl_dollar, 2),
                        pnl_pct=round((leg['net_credit'] - exit_val) / leg['net_credit'] * 100, 1),
                        hit_target=exit_reason == 'zero_out'))
                if all(triggered.values()):
                    break
            rows.extend(day_rows)
            if day_rows:
                n_done += 1
            else:
                n_days_no_trigger += 1
            if n_done % 100 == 0 and n_done:
                print(f'{symbol} {day}: {n_done} days with >=1 trade', flush=True)
        print(f'{symbol} TOTAL: {n_done} days triggered (>=1 side), {n_days_no_trigger} no trigger, of {len(days)} days', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_cci_entry.csv', index=False)
    for sym in ('SPX', 'QQQ'):
        d = df[df.symbol == sym]
        n = len(d)
        if n == 0:
            print(f'{sym}: no trades')
            continue
        gross_p = d.pnl_dollar[d.pnl_dollar > 0].sum()
        gross_l = -d.pnl_dollar[d.pnl_dollar < 0].sum()
        pf = gross_p / gross_l if gross_l else float('inf')
        n_days = d.day.nunique()
        n_both = d.groupby('day').size().eq(2).sum()
        print(f"\n=== {sym} (n={n} legs across {n_days} days, {n_both} days both sides triggered) ===")
        print(f"  win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} "
              f"avg/trade=${d.pnl_dollar.mean():.1f} worst=${d.pnl_dollar.min():.0f} PF={pf:.2f}")
        for side in ('call', 'put'):
            ds = d[d.side == side]
            if len(ds):
                print(f'    {side}: n={len(ds)} win={(ds.pnl_dollar>0).mean()*100:.1f}% sum$={ds.pnl_dollar.sum():+.0f}')
    print('\nelapsed', time.time() - t0)
