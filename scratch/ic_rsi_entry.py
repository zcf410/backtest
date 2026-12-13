"""
Same entry variant as ic_cci_entry.py, but RSI(14) instead of CCI(14) --
standard overbought/oversold thresholds (70/30) on 5-min closes, checked
from 12:00 ET onward. Everything else (±1sigma strikes, same width, same
exit, independent per-side trigger) is identical -- see that file's
docstring for the full rule.

  RSI > 70  -> sell a CALL credit spread (fade the up-move)
  RSI < 30  -> sell a PUT  credit spread (fade the down-move)
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
from ic_lib import DB, SYMBOLS, day_opt_frame, load_underlying
from ic_cci_entry import resample_5m, nearest, leg_entry, chain_snapshot, fetch_path, WIDTH, ZERO_OUT_THRESH, MULT

RSI_PERIOD = 14
RSI_CHECK_START = '12:00'
RSI_HI, RSI_LO = 70.0, 30.0


def compute_rsi(bars5, period=RSI_PERIOD):
    close = bars5['c']
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss
    rsi = 100 - 100 / (1 + rs)
    return rsi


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
            rsi = compute_rsi(bars5)
            check_bars = bars5[bars5.index.strftime('%H:%M') >= RSI_CHECK_START]
            if check_bars.empty:
                continue

            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue

            triggered = {'call': False, 'put': False}
            day_rows = []
            for t, bar in check_bars.iterrows():
                r = rsi.get(t)
                if pd.isna(r):
                    continue
                for side, cond in (('call', r > RSI_HI), ('put', r < RSI_LO)):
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
                        rsi=round(r, 1), spot=spot, em=round(em, 2),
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
    df.to_csv('ic_rsi_entry.csv', index=False)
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
