import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
from ic_lib import (DB, SYMBOLS, NY, RISK_FREE, bs_delta, bs_gamma, implied_vol, day_opt_frame, load_underlying,
                    implied_vol_vec, bs_gamma_vec)

ZERO_OUT_THRESH = 0.01
MULT = 100
CHECKPOINTS = ["10:00", "10:30", "11:00", "11:30", "12:00"]
STRIKE_BAND_PCT = 0.05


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


def compute_gex(spot, checkpoint_t, odf):
    close_t = checkpoint_t.normalize() + pd.Timedelta(hours=16)
    T = (close_t - checkpoint_t).total_seconds() / (365 * 24 * 3600)
    checkpoint_ts = int(checkpoint_t.tz_convert('UTC').timestamp() * 1000)
    lo, hi = spot * (1 - STRIKE_BAND_PCT), spot * (1 + STRIKE_BAND_PCT)
    band = odf[(odf.strike >= lo) & (odf.strike <= hi) & (odf.ts <= checkpoint_ts)]
    if band.empty:
        return None
    prices = band.sort_values('ts').groupby(['right', 'strike']).last().reset_index()
    vols = band.groupby(['right', 'strike'])['v'].sum().reset_index()
    vols = vols[vols.v > 0]
    m = pd.merge(prices[['right', 'strike', 'c']], vols, on=['right', 'strike'])
    if m.empty:
        return None
    K = m['strike'].to_numpy(dtype=float)
    price = m['c'].to_numpy(dtype=float)
    is_call = (m['right'] == 'C').to_numpy()
    S_arr = np.full_like(K, spot, dtype=float)
    T_arr = np.full_like(K, T, dtype=float)
    iv = implied_vol_vec(price, S_arr, K, T_arr, RISK_FREE, is_call)
    gamma = bs_gamma_vec(S_arr, K, T_arr, RISK_FREE, iv)
    sign = np.where(is_call, 1.0, -1.0)
    contrib = np.where(np.isnan(iv), 0.0, sign * gamma * m['v'].to_numpy(dtype=float))
    return float(contrib.sum())


def find_gex_positive_entry(day_df, odf):
    for cp in CHECKPOINTS:
        bars = day_df.between_time(cp, cp)
        if bars.empty:
            continue
        spot = bars.iloc[0]['o']
        t = bars.index[0]
        gex = compute_gex(spot, t, odf)
        if gex is not None and gex > 0:
            return t, spot
    return None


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
        exit_val, hit_target = hit.iloc[0]['ic_cost'], True
    else:
        exit_val, hit_target = m.iloc[-1]['ic_cost'], False
    pnl_dollar = (net_credit - exit_val) * MULT
    return dict(day=day, symbol=symbol, net_credit=net_credit, pnl_dollar=pnl_dollar, hit_target=hit_target)


DELTAS = [0.05, 0.07, 0.10, 0.12, 0.15, 0.20, 0.25]
CONFIGS = [('SPX', 20, True)] + [('QQQ', 10, False) for _ in [1]]
CONFIGS = [('SPX', 20, True), ('QQQ', 10, False)]


def run():
    con = sqlite3.connect(DB)
    all_rows = []
    for symbol, width, use_gex in CONFIGS:
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        for target_delta in DELTAS:
            n_done = 0
            for day in days:
                if day == '2025-04-09':
                    continue
                day_df = und[und.day == day].set_index('t')
                odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
                if odf.empty:
                    continue
                if use_gex:
                    found = find_gex_positive_entry(day_df, odf)
                    if found is None:
                        continue
                    entry_t, spot = found
                else:
                    bars = day_df.between_time('10:00', '10:00')
                    if bars.empty:
                        continue
                    spot = bars.iloc[0]['o']
                    entry_t = bars.index[0]
                entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)
                r = build_and_simulate(symbol, day, spot, entry_t, entry_ts, odf, width, target_delta)
                if r is None:
                    continue
                r['width'] = width
                r['delta'] = target_delta
                all_rows.append(r)
                n_done += 1
            print(f'{symbol} delta={target_delta} width={width} gex={use_gex}: {n_done} trades', flush=True)
    con.close()
    return pd.DataFrame(all_rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_pf_delta_sweep.csv', index=False)

    def pf(s):
        gp = s[s > 0].sum(); gl = abs(s[s <= 0].sum())
        return gp / gl if gl > 0 else float('inf')

    for symbol, width, use_gex in CONFIGS:
        for delta in DELTAS:
            d = df[(df.symbol == symbol) & (df.delta == delta) & (df.width == width)]
            if d.empty:
                continue
            s = d['pnl_dollar']
            print(f'{symbol} delta={delta} width={width} gex={use_gex}: n={len(s)} win={(s>0).mean()*100:.1f}% '
                  f'sum=${s.sum():+.0f} worst=${s.min():.0f} PF={pf(s):.2f}')
    print('elapsed', time.time() - t0)
