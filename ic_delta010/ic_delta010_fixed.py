"""
Plain fixed-delta=0.10 variant of the main IC strategy (same entry gating,
width, exit as ic_gex_backtest.py/ic_final.py -- only TARGET_DELTA changes,
fixed at 0.10 for the ENTIRE history, not tiered/dynamic). Tests whether
simply going further OTM across the board -- not just on flagged high-vol
days, which already failed in ic_dynamic_delta.py -- helps specifically in
2026's structurally higher-tail-risk regime.
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_gex_backtest import compute_gex, CHECKPOINTS as GEX_CHECKPOINTS
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

WIDTH_BY_SYM = {'SPX': 50.0, 'QQQ': 10.0}
USE_GEX = {'SPX': True, 'QQQ': False}
ic_final.TARGET_DELTA = 0.10


def find_gex_positive_entry(day_df, odf):
    for cp in GEX_CHECKPOINTS:
        bars = day_df.between_time(cp, cp)
        if bars.empty:
            continue
        spot, t = bars.iloc[0]['o'], bars.index[0]
        gex = compute_gex(spot, t, odf)
        if gex is not None and gex > 0:
            return t, spot, gex
    return None


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        ic_final.WIDTH = WIDTH_BY_SYM[symbol]
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done = 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue

            if USE_GEX[symbol]:
                found = find_gex_positive_entry(day_df, odf)
                if found is None:
                    continue
                entry_t, spot, _ = found
            else:
                bars = day_df.between_time('10:00', '10:00')
                if bars.empty:
                    continue
                spot, entry_t = bars.iloc[0]['o'], bars.index[0]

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
            rows.append({'day': day, 'symbol': symbol, **pos, 'exit_val': exit_val,
                         'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar,
                         'pnl_pct': (pos['net_credit'] - exit_val) / pos['net_credit'] * 100,
                         'hit_target': exit_reason == 'zero_out'})
            n_done += 1
            if n_done % 100 == 0:
                print(f'{symbol} {day}: {n_done} done', flush=True)
        print(f'{symbol} TOTAL: {n_done} entries of {len(days)} days', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_delta010_fixed.csv', index=False)
    for sym in ('SPX', 'QQQ'):
        d = df[df.symbol == sym]
        n = len(d)
        gross_p = d.pnl_dollar[d.pnl_dollar > 0].sum()
        gross_l = -d.pnl_dollar[d.pnl_dollar < 0].sum()
        pf = gross_p / gross_l if gross_l else float('inf')
        print(f"\n=== {sym} (n={n}) ===")
        print(f"  win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} worst=${d.pnl_dollar.min():.0f} PF={pf:.2f}")
    print('\nelapsed', time.time() - t0)
