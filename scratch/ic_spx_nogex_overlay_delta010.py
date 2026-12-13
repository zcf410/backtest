"""
SPX-only, no-GEX version of the 13:00 overlay sleeve (ic_afternoon_delta010_gex.py
minus the SPX GEX gate) -- used to test what removing GEX filtering from the
COMBINED strategy (10:00 main + 13:00 overlay) would have done, continuing the
same question already tested for the 10:00 sleeve alone (ic_spx_nogex_delta010.py).
QQQ is untouched by this (QQQ was never GEX-gated in either sleeve), so only
these SPX rows need regenerating -- combine with ic_afternoon_delta010_gex.csv's
existing QQQ rows for the full no-GEX overlay picture.
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame
from ic_afternoon_delta010 import build_entry, fetch_merged_path, ENTRY_TIME_STR, ZERO_OUT_THRESH, MULT


def run():
    con = sqlite3.connect(DB)
    rows = []
    symbol = 'SPX'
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
    df.to_csv('ic_spx_nogex_overlay_delta010.csv', index=False)
    n = len(df)
    gross_p = df.pnl_dollar[df.pnl_dollar > 0].sum()
    gross_l = -df.pnl_dollar[df.pnl_dollar < 0].sum()
    pf = gross_p / gross_l if gross_l else float('inf')
    print(f"\nSPX overlay no-GEX (13:00, delta 0.10): n={n} win={(df.pnl_dollar>0).mean()*100:.1f}% "
          f"sum$={df.pnl_dollar.sum():+.0f} worst=${df.pnl_dollar.min():.0f} PF={pf:.2f}")
    print('elapsed', time.time() - t0)
