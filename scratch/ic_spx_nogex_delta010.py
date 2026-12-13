"""
SPX without GEX filtering -- fixed 10:00 entry (same as QQQ), delta 0.10,
width 50pt, zero-out/EOD exit. Compares against ic_delta010_fixed.csv's
GEX-filtered SPX rows (the current live config) to see what removing the
GEX gate would have done across the full local-DB history.
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

ic_final.WIDTH = 50.0
ic_final.TARGET_DELTA = 0.10


def run():
    con = sqlite3.connect(DB)
    rows = []
    symbol = 'SPX'
    und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
    days = sorted(und.day.unique())
    n_done = 0
    for day in days:
        day_df = und[und.day == day].set_index('t')
        bars = day_df.between_time('10:00', '10:00')
        if bars.empty:
            continue
        spot, entry_t = bars.iloc[0]['o'], bars.index[0]
        entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)
        odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
        if odf.empty:
            continue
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
            print(f'{day}: {n_done} done', flush=True)
    print(f'TOTAL: {n_done} entries of {len(days)} days', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_spx_nogex_delta010.csv', index=False)
    n = len(df)
    gross_p = df.pnl_dollar[df.pnl_dollar > 0].sum()
    gross_l = -df.pnl_dollar[df.pnl_dollar < 0].sum()
    pf = gross_p / gross_l if gross_l else float('inf')
    print(f"\nSPX no-GEX (fixed 10:00, delta 0.10): n={n} win={(df.pnl_dollar>0).mean()*100:.1f}% "
          f"sum$={df.pnl_dollar.sum():+.0f} worst=${df.pnl_dollar.min():.0f} PF={pf:.2f}")
    print('elapsed', time.time() - t0)
