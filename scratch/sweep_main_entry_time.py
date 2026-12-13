"""
Sweeps the main (0DTE IC) sleeve's entry time at 30-min intervals, delta 0.10,
width SPX 50 / QQQ 10, no GEX filter (isolating pure entry-timing effect from
the GEX-gate question, which has already been tested separately -- see
ic_delta010_realgex.py). Same zero-out/EOD exit rule throughout. Full local-DB
history (2024-10-16 to 2026-10-23).

Own loop (not ic_final.run(), which shares one WIDTH across both symbols) --
sets ic_final.WIDTH per symbol before each build_entry call, same pattern as
ic_delta010_fixed.py / ic_spx_nogex_delta010.py, just parameterized by entry
time as well as symbol.
"""
import sys
import time
import json
import sqlite3
import pandas as pd
sys.path.insert(0, '.')
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

ic_final.TARGET_DELTA = 0.10
WIDTH_BY_SYM = {'SPX': 50.0, 'QQQ': 10.0}

ENTRY_TIMES = ['10:00', '10:30', '11:00', '11:30', '12:00', '12:30', '13:00', '13:30', '14:00']


def run_one(con, symbol, entry_time_str):
    ic_final.WIDTH = WIDTH_BY_SYM[symbol]
    und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
    days = sorted(und.day.unique())
    rows = []
    for day in days:
        day_df = und[und.day == day].set_index('t')
        entry_bars = day_df.between_time(entry_time_str, entry_time_str)
        if entry_bars.empty:
            continue
        spot = entry_bars.iloc[0]['o']
        entry_t = entry_bars.index[0]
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
    return pd.DataFrame(rows)


def summarize(d):
    d = d.dropna(subset=['net_credit', 'exit_val', 'pnl_dollar', 'pnl_pct'])
    n = len(d)
    if n == 0:
        return None
    wins = d[d.pnl_dollar > 0]
    gp = wins.pnl_dollar.sum()
    gl = -d[d.pnl_dollar <= 0].pnl_dollar.sum()
    pf = gp / gl if gl else float('inf')
    return {
        'n': n, 'win_rate': float((d.pnl_dollar > 0).mean()),
        'sum_dollar': float(d.pnl_dollar.sum()), 'worst_dollar': float(d.pnl_dollar.min()),
        'best_dollar': float(d.pnl_dollar.max()), 'pf': float(pf),
        'avg_credit': float(d.net_credit.mean()),
    }


def run():
    con = sqlite3.connect(DB)
    results = {}
    for t in ENTRY_TIMES:
        print(f'=== entry time {t} ===', flush=True)
        t0 = time.time()
        per_symbol = {}
        all_rows = []
        for sym in ('SPX', 'QQQ'):
            df = run_one(con, sym, t)
            all_rows.append(df)
            s = summarize(df)
            per_symbol[sym] = s
            if s:
                print(f'  {sym}: n={s["n"]} win={s["win_rate"]*100:.1f}% sum$={s["sum_dollar"]:+.0f} '
                      f'worst=${s["worst_dollar"]:.0f} PF={s["pf"]:.2f}', flush=True)
        results[t] = per_symbol
        pd.concat(all_rows, ignore_index=True).to_csv(f'sweep_entry_{t.replace(":", "")}.csv', index=False)
        print(f'  elapsed {time.time()-t0:.0f}s', flush=True)
    con.close()

    json.dump(results, open('sweep_main_entry_time_results.json', 'w'), indent=2)
    print('\n=== SUMMARY ===')
    for t in ENTRY_TIMES:
        for sym in ('SPX', 'QQQ'):
            s = results[t].get(sym)
            if s:
                print(f'{t} {sym}: n={s["n"]} win={s["win_rate"]*100:.1f}% sum$={s["sum_dollar"]:+.0f} '
                      f'worst=${s["worst_dollar"]:.0f} PF={s["pf"]:.2f}')


if __name__ == '__main__':
    t0 = time.time()
    run()
    print('\ntotal elapsed', time.time() - t0)
