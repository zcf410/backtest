import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
from ic_lib import (DB, SYMBOLS, NY, RISK_FREE, bs_delta, bs_gamma, implied_vol, day_opt_frame, load_underlying,
                    implied_vol_vec, bs_gamma_vec)
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT

CHECKPOINTS = ["10:00", "10:30", "11:00", "11:30", "12:00"]
STRIKE_BAND_PCT = 0.05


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
    vols = vols[vols.v > 0]  # zero-volume strikes contribute nothing to GEX -- skip the IV solve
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
    """Scan checkpoints 10:00..12:00, return (entry_t, spot, gex) at first positive GEX, else None."""
    for cp in CHECKPOINTS:
        bars = day_df.between_time(cp, cp)
        if bars.empty:
            continue
        spot = bars.iloc[0]['o']
        t = bars.index[0]
        gex = compute_gex(spot, t, odf)
        if gex is not None and gex > 0:
            return t, spot, gex
    return None


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done, n_skipped_gex = 0, 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue
            found = find_gex_positive_entry(day_df, odf)
            if found is None:
                n_skipped_gex += 1
                continue
            entry_t, spot, gex = found
            entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)

            pos = build_entry(symbol, day, spot, entry_t, entry_ts, odf)
            if pos is None:
                continue
            m = fetch_merged_path(con, symbol, day, entry_ts, pos)
            if m is None or m.empty:
                continue
            hit = m[m.ic_cost <= ZERO_OUT_THRESH]
            if len(hit):
                exit_val, exit_reason = hit.iloc[0]['ic_cost'], 'zero_out'
            else:
                exit_val, exit_reason = m.iloc[-1]['ic_cost'], 'eod'
            pnl_dollar = (pos['net_credit'] - exit_val) * MULT
            rows.append({'day': day, 'symbol': symbol, 'entry_time': entry_t.strftime('%H:%M'), 'gex': gex, **pos,
                         'exit_val': exit_val, 'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar,
                         'pnl_pct': (pos['net_credit'] - exit_val) / pos['net_credit'] * 100,
                         'hit_target': exit_reason == 'zero_out'})
            n_done += 1
            if n_done % 50 == 0:
                print(f'{symbol} {day}: {n_done} entries, {n_skipped_gex} skipped(gex never positive)', flush=True)
        print(f'{symbol} TOTAL: {n_done} entries, {n_skipped_gex} skipped (gex never positive by 12:00) of {len(days)} days')
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_trades_gex.csv', index=False)
    for sym in ['SPX', 'QQQ']:
        d = df[df.symbol == sym]
        print(f"{sym}: n={len(d)} win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} worst=${d.pnl_dollar.min():.0f}")
        print('  entry time distribution:', d.entry_time.value_counts().to_dict())
    print('elapsed', time.time() - t0)
