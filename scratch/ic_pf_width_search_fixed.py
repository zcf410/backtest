import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
from ic_lib import DB, SYMBOLS, NY, RISK_FREE, bs_delta, implied_vol, day_opt_frame, load_underlying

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


def px(df, strike):
    r = df.loc[df.strike == strike, 'price']
    return float(r.iloc[0]) if len(r) else None


def build_and_simulate(symbol, day, spot, entry_t, entry_ts, odf, width, target_delta):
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
    short_call = find_delta_strike(otm_calls, 'C', target_delta, spot, T)
    short_put = find_delta_strike(otm_puts, 'P', target_delta, spot, T)
    if short_call is None or short_put is None:
        return None

    long_call = nearest(calls, short_call + width)
    long_put = nearest(puts, short_put - width)
    if long_call == short_call or long_put == short_put:
        return None

    sc_px, lc_px = px(calls, short_call), px(calls, long_call)
    sp_px, lp_px = px(puts, short_put), px(puts, long_put)
    if None in (sc_px, lc_px, sp_px, lp_px):
        return None
    net_credit = (sc_px - lc_px) + (sp_px - lp_px)
    if net_credit <= 0:
        return None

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
    if m.empty:
        return None

    hit = m[m.ic_cost <= ZERO_OUT_THRESH]
    if len(hit):
        exit_val_nostop, hit_target = hit.iloc[0]['ic_cost'], True
    else:
        exit_val_nostop, hit_target = m.iloc[-1]['ic_cost'], False

    max_ic_cost = float(m.ic_cost.max())
    pnl_nostop = (net_credit - exit_val_nostop) * MULT

    # record exit path in case we want to test stops post-hoc precisely:
    # first time ic_cost reaches a given stop_level
    costs = m['ic_cost'].to_numpy()

    def exit_with_stop(stop_mult):
        if stop_mult is None:
            return pnl_nostop
        stop_level = stop_mult * net_credit
        idx_zero = np.argmax(costs <= ZERO_OUT_THRESH) if (costs <= ZERO_OUT_THRESH).any() else None
        idx_stop = np.argmax(costs >= stop_level) if (costs >= stop_level).any() else None
        if idx_zero is not None and (idx_stop is None or idx_zero <= idx_stop):
            exit_val = costs[idx_zero]
        elif idx_stop is not None:
            exit_val = costs[idx_stop]
        else:
            exit_val = costs[-1]
        return (net_credit - exit_val) * MULT

    return dict(day=day, symbol=symbol, entry_time=entry_t.strftime("%H:%M"), width=width, net_credit=net_credit, max_ic_cost=max_ic_cost,
                pnl_nostop=pnl_nostop, hit_target=hit_target,
                pnl_stop1_5=exit_with_stop(1.5), pnl_stop2=exit_with_stop(2.0),
                pnl_stop2_5=exit_with_stop(2.5), pnl_stop3=exit_with_stop(3.0))


CONFIGS = [
    ('SPX', '13:00', 5, 0.15),
    ('SPX', '13:00', 8, 0.15),
    ('SPX', '13:00', 15, 0.15),
    ('QQQ', '10:00', 3, 0.15),
    ('QQQ', '10:00', 5, 0.15),
    ('QQQ', '10:00', 8, 0.15),
]


def run():
    con = sqlite3.connect(DB)
    all_rows = []
    for symbol, entry_time_str, width, target_delta in CONFIGS:
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done = 0
        for day in days:
            if day == '2025-04-09':
                continue
            day_df = und[und.day == day].set_index('t')
            bars = day_df.between_time(entry_time_str, entry_time_str)
            if bars.empty:
                continue
            spot = bars.iloc[0]['o']
            entry_t = bars.index[0]
            entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue
            r = build_and_simulate(symbol, day, spot, entry_t, entry_ts, odf, width, target_delta)
            if r is None:
                continue
            all_rows.append(r)
            n_done += 1
            if n_done % 50 == 0:
                print(f'{symbol} {entry_time_str}/{width}pt {day}: {n_done}/{len(days)}', flush=True)
    con.close()
    return pd.DataFrame(all_rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_pf_width_results.csv', index=False)

    def pf(s):
        gp = s[s > 0].sum(); gl = abs(s[s <= 0].sum())
        return gp / gl if gl > 0 else float('inf')

    for symbol, entry_time_str, width, target_delta in CONFIGS:
        d = df[(df.symbol == symbol) & (df.entry_time == entry_time_str) & (df.width == width)]
        for col, label in [('pnl_nostop', 'no stop'), ('pnl_stop1_5', '1.5x'), ('pnl_stop2', '2x'),
                            ('pnl_stop2_5', '2.5x'), ('pnl_stop3', '3x')]:
            s = d[col]
            print(f'{symbol} {entry_time_str}/{width}pt {label}: n={len(s)} win={(s>0).mean()*100:.1f}% '
                  f'sum=${s.sum():+.0f} worst=${s.min():.0f} PF={pf(s):.2f}')
        print()
    print('elapsed', time.time() - t0)
