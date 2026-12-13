import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
from ic_lib import DB, SYMBOLS, NY, RISK_FREE, bs_delta, implied_vol, day_opt_frame, load_underlying

ENTRY_TIMES = ["11:00", "12:00", "13:00", "14:00"]
WIDTHS = [10, 20, 30, 40, 50]
TARGET_DELTA = 0.15
ZERO_OUT_THRESH = 0.01
MULT = 100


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


def nearest(df, target):
    return df.iloc[(df.strike - target).abs().argmin()]['strike']


def entry_snapshot(spot, entry_t, entry_ts, odf):
    close_t = entry_t.normalize() + pd.Timedelta(hours=16)
    T = (close_t - entry_t).total_seconds() / (365 * 24 * 3600)
    if T <= 0:
        return None

    at_entry = odf[odf.ts >= entry_ts].sort_values('ts').groupby('contract').first().reset_index()
    at_entry = at_entry[['contract', 'right', 'strike', 'c']].rename(columns={'c': 'price'})
    calls = at_entry[at_entry.right == 'C'].sort_values('strike').reset_index(drop=True)
    puts = at_entry[at_entry.right == 'P'].sort_values('strike').reset_index(drop=True)
    if calls.empty or puts.empty:
        return None

    otm_calls = calls[calls.strike > spot].reset_index(drop=True)
    otm_puts = puts[puts.strike < spot].sort_values('strike', ascending=False).reset_index(drop=True)
    short_call = find_delta_strike(otm_calls, 'C', TARGET_DELTA, spot, T)
    short_put = find_delta_strike(otm_puts, 'P', TARGET_DELTA, spot, T)
    if short_call is None or short_put is None:
        return None
    return dict(T=T, calls=calls, puts=puts, short_call=short_call, short_put=short_put)


def px(df, strike):
    r = df.loc[df.strike == strike, 'price']
    return float(r.iloc[0]) if len(r) else None


def simulate(odf, day, symbol, entry_ts, short_call, long_call, short_put, long_put):
    prefix = SYMBOLS[symbol]['opt_prefix']

    def cname(right, strike):
        yymmdd = day[2:4] + day[5:7] + day[8:10]
        strike_code = f'{int(round(strike*1000)):08d}'
        return f'{prefix}{yymmdd}{right}{strike_code}'

    legs = {'sc': cname('C', short_call), 'lc': cname('C', long_call),
            'sp': cname('P', short_put), 'lp': cname('P', long_put)}
    frames = {}
    for key, contract in legs.items():
        sub = odf[(odf.contract == contract) & (odf.ts >= entry_ts)][['ts', 'c']].sort_values('ts')
        if sub.empty:
            return None
        frames[key] = sub.rename(columns={'c': key})
    m = frames['sc']
    for key in ('lc', 'sp', 'lp'):
        m = pd.merge_asof(m.sort_values('ts'), frames[key].sort_values('ts'), on='ts', direction='nearest')
    m['ic_cost'] = (m['sc'] - m['lc']) + (m['sp'] - m['lp'])
    return m


def run_day_symbol(symbol, day, und_day_df, odf):
    rows = []
    for et in ENTRY_TIMES:
        bars = und_day_df.between_time(et, et)
        if bars.empty:
            continue
        spot = bars.iloc[0]['o']
        entry_t = bars.index[0]
        entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)

        snap = entry_snapshot(spot, entry_t, entry_ts, odf)
        if snap is None:
            continue
        T, calls, puts = snap['T'], snap['calls'], snap['puts']
        short_call, short_put = snap['short_call'], snap['short_put']
        sc_px, sp_px = px(calls, short_call), px(puts, short_put)
        if sc_px is None or sp_px is None:
            continue

        for width in WIDTHS:
            long_call = nearest(calls, short_call + width)
            long_put = nearest(puts, short_put - width)
            if long_call == short_call or long_put == short_put:
                continue
            lc_px, lp_px = px(calls, long_call), px(puts, long_put)
            if lc_px is None or lp_px is None:
                continue
            net_credit = (sc_px - lc_px) + (sp_px - lp_px)
            if net_credit <= 0:
                continue

            m = simulate(odf, day, symbol, entry_ts, short_call, long_call, short_put, long_put)
            if m is None or m.empty:
                continue
            hit = m[m.ic_cost <= ZERO_OUT_THRESH]
            if len(hit):
                exit_val, exit_reason = hit.iloc[0]['ic_cost'], 'zero_out'
            else:
                exit_val, exit_reason = m.iloc[-1]['ic_cost'], 'eod'
            pnl_dollar = (net_credit - exit_val) * MULT
            rows.append({'symbol': symbol, 'day': day, 'entry_time': et, 'width': width,
                         'net_credit': net_credit, 'pnl_dollar': pnl_dollar,
                         'hit_target': exit_reason == 'zero_out'})
    return rows


def run():
    con = sqlite3.connect(DB)
    all_rows = []
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done = 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue
            rows = run_day_symbol(symbol, day, day_df, odf)
            all_rows.extend(rows)
            n_done += 1
            if n_done % 50 == 0:
                print(f'{symbol} {day}: {n_done}/{len(days)} days, {len(all_rows)} combo-trades so far', flush=True)
    con.close()
    return pd.DataFrame(all_rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_grid_search_results.csv', index=False)
    print('total combo-trades:', len(df))
    print('elapsed', time.time() - t0)
