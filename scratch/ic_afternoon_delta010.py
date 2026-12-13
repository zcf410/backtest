"""
Same entry variant as ic_afternoon_sigma.py (13:00 ET, single-side by
direction-since-open, same width, same exit) but with the SHORT STRIKE
picked by delta-0.15 (the current strategy's method) instead of +/-1sigma
distance -- isolates which strike-selection method is actually better,
holding everything else (entry time, direction logic, width, exit) fixed.

  Entry:  13:00 ET.
  Strike: ONE side only, picked by spot(13:00) vs open(09:30):
            spot >= open  -> call side: short_call at delta 0.15 (OTM calls)
            spot <  open  -> put side:  short_put  at delta 0.15 (OTM puts)
          long strike = short +/- WIDTH, same as the current strategy.
  Width:  SPX 50pt, QQQ 10pt (unchanged).
  Exit:   zero-out (<=$0.01) else EOD (unchanged).
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
from ic_lib import DB, SYMBOLS, NY, RISK_FREE, bs_delta, implied_vol, day_opt_frame, load_underlying

ENTRY_TIME_STR = '13:00'
WIDTH = {'SPX': 50.0, 'QQQ': 10.0}
TARGET_DELTA = 0.10
ZERO_OUT_THRESH = 0.01
MULT = 100


def nearest(df, target):
    return df.iloc[(df.strike - target).abs().argmin()]['strike']


def find_delta_strike(rows, right, target, spot, T):
    best_strike, best_diff = None, None
    for _, row in rows.iterrows():
        iv = implied_vol(row['price'], spot, row['strike'], T, RISK_FREE, right)
        if iv is None:
            continue
        delta = bs_delta(spot, row['strike'], T, RISK_FREE, iv, right)
        diff = abs(abs(delta) - target)
        if best_diff is None or diff < best_diff:
            best_diff, best_strike = diff, row['strike']
        if abs(delta) < target * 0.3:
            break
    return best_strike


def build_entry(symbol, day, open_spot, spot, entry_t, entry_ts, odf):
    close_t = entry_t.normalize() + pd.Timedelta(hours=16)
    T = (close_t - entry_t).total_seconds() / (365 * 24 * 3600)

    at_entry = odf[odf.ts >= entry_ts].sort_values('ts').groupby('contract').first().reset_index()
    at_entry = at_entry[['contract', 'right', 'strike', 'c']].rename(columns={'c': 'price'})
    calls = at_entry[at_entry.right == 'C'].sort_values('strike').reset_index(drop=True)
    puts = at_entry[at_entry.right == 'P'].sort_values('strike').reset_index(drop=True)
    if calls.empty or puts.empty:
        return None

    atm_call_row = calls.iloc[(calls.strike - spot).abs().argmin()]
    atm_put_row = puts.iloc[(puts.strike - spot).abs().argmin()]
    em = atm_call_row['price'] + atm_put_row['price']  # kept only for EM_pct reporting, not used for strike selection

    def px(df, strike):
        r = df.loc[df.strike == strike, 'price']
        return float(r.iloc[0]) if len(r) else None

    side = 'call' if spot >= open_spot else 'put'
    width = WIDTH[symbol]
    if side == 'call':
        otm_calls = calls[calls.strike > spot].reset_index(drop=True)
        short_k = find_delta_strike(otm_calls, 'C', TARGET_DELTA, spot, T)
        if short_k is None:
            return None
        long_k = nearest(calls, short_k + width)
        if long_k == short_k:
            return None
        s_px, l_px = px(calls, short_k), px(calls, long_k)
        if None in (s_px, l_px):
            return None
        net_credit = s_px - l_px
        strikes = dict(short_call=short_k, long_call=long_k, short_put=None, long_put=None)
    else:
        otm_puts = puts[puts.strike < spot].sort_values('strike', ascending=False).reset_index(drop=True)
        short_k = find_delta_strike(otm_puts, 'P', TARGET_DELTA, spot, T)
        if short_k is None:
            return None
        long_k = nearest(puts, short_k - width)
        if long_k == short_k:
            return None
        s_px, l_px = px(puts, short_k), px(puts, long_k)
        if None in (s_px, l_px):
            return None
        net_credit = s_px - l_px
        strikes = dict(short_call=None, long_call=None, short_put=short_k, long_put=long_k)

    if net_credit <= 0:
        return None
    return dict(spot=spot, open_spot=open_spot, em=em, em_pct=em / spot * 100, side=side,
                **strikes, net_credit=net_credit)


def fetch_merged_path(con, symbol, day, entry_ts, pos):
    prefix = SYMBOLS[symbol]['opt_prefix']

    def contract_name(right, strike):
        yymmdd = day[2:4] + day[5:7] + day[8:10]
        strike_code = f'{int(round(strike * 1000)):08d}'
        return f'{prefix}{yymmdd}{right}{strike_code}'

    if pos['side'] == 'call':
        legs = {'s': contract_name('C', pos['short_call']), 'l': contract_name('C', pos['long_call'])}
    else:
        legs = {'s': contract_name('P', pos['short_put']), 'l': contract_name('P', pos['long_put'])}

    frames = {}
    for key, contract in legs.items():
        t = pd.read_sql('select ts,c from opt_1m where day=? and contract=? and ts>=? order by ts',
                         con, params=(day, contract, entry_ts))
        if t.empty:
            return None
        frames[key] = t.rename(columns={'c': key})
    m = pd.merge_asof(frames['s'].sort_values('ts'), frames['l'].sort_values('ts'), on='ts', direction='nearest')
    m = m.sort_values('ts').reset_index(drop=True)
    m['cost'] = m['s'] - m['l']
    return m


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done, n_skip = 0, 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            open_bars = day_df.between_time('09:30', '09:30')
            entry_bars = day_df.between_time(ENTRY_TIME_STR, ENTRY_TIME_STR)
            if open_bars.empty or entry_bars.empty:
                n_skip += 1
                continue
            open_spot = open_bars.iloc[0]['o']
            spot = entry_bars.iloc[0]['o']
            entry_t = entry_bars.index[0]
            entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)

            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                n_skip += 1
                continue
            pos = build_entry(symbol, day, open_spot, spot, entry_t, entry_ts, odf)
            if pos is None:
                n_skip += 1
                continue
            m = fetch_merged_path(con, symbol, day, entry_ts, pos)
            if m is None or m.empty:
                n_skip += 1
                continue

            hit = m[m.cost <= ZERO_OUT_THRESH]
            if len(hit):
                exit_val, exit_reason = hit.iloc[0]['cost'], 'zero_out'
            else:
                exit_val, exit_reason = m.iloc[-1]['cost'], 'eod'
            pnl_dollar = (pos['net_credit'] - exit_val) * MULT
            rows.append({'day': day, 'symbol': symbol, **pos, 'exit_val': exit_val,
                         'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar,
                         'pnl_pct': (pos['net_credit'] - exit_val) / pos['net_credit'] * 100,
                         'hit_target': exit_reason == 'zero_out'})
            n_done += 1
            if n_done % 100 == 0:
                print(f'{symbol} {day}: {n_done} done, {n_skip} skipped', flush=True)
        print(f'{symbol} TOTAL: {n_done} entries, {n_skip} skipped of {len(days)} days', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_afternoon_delta010.csv', index=False)
    for sym in ('SPX', 'QQQ'):
        d = df[df.symbol == sym]
        n = len(d)
        gross_p = d.pnl_dollar[d.pnl_dollar > 0].sum()
        gross_l = -d.pnl_dollar[d.pnl_dollar < 0].sum()
        pf = gross_p / gross_l if gross_l else float('inf')
        print(f"\n=== {sym} (n={n}) ===")
        print(f"  win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} "
              f"avg/trade=${d.pnl_dollar.mean():.1f} worst=${d.pnl_dollar.min():.0f} PF={pf:.2f}")
        print('  side counts:', d.side.value_counts().to_dict())
        for side in ('call', 'put'):
            ds = d[d.side == side]
            if len(ds):
                print(f'    {side}: n={len(ds)} win={(ds.pnl_dollar>0).mean()*100:.1f}% sum$={ds.pnl_dollar.sum():+.0f}')
    print('\nelapsed', time.time() - t0)
