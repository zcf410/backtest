"""
Stop-loss test on the CURRENT strategy config (SPX: GEX-gated entry, width
50; QQQ: fixed 10:00, width 10; both delta 0.15) -- the old stop-data numbers
embedded in ic_report.html are stale (from an early pre-GEX/pre-width-tuning
experiment, much smaller $ totals). This reruns on the local sqlite (through
2026-10-23 -- the bulk of the dataset; doesn't touch the OWL-extension days)
with the SAME entry logic as the published backtest (no range-fallback --
that rule postdates this dataset and isn't in the published numbers either).

Stop rule: exit the moment loss-so-far reaches N times the credit collected,
i.e. cost_to_close >= net_credit * (1 + N), checked alongside the normal
zero-out threshold at every available price tick -- whichever comes first.
Tested for N in {3, 4, 5} per the request ("3倍到5倍").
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
STOP_MULTS = [3, 4, 5]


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

            net_credit = pos['net_credit']
            row = dict(day=day, symbol=symbol, net_credit=net_credit)

            # nostop (matches the published baseline exactly)
            hit = m[m.ic_cost <= ZERO_OUT_THRESH]
            nostop_exit = hit.iloc[0]['ic_cost'] if len(hit) else m.iloc[-1]['ic_cost']
            row['nostop_pnl'] = (net_credit - nostop_exit) * MULT

            # each stop variant: first of {zero-out, stop trigger} across the path
            for mult in STOP_MULTS:
                stop_level = net_credit * (1 + mult)
                triggered = m[(m.ic_cost <= ZERO_OUT_THRESH) | (m.ic_cost >= stop_level)]
                exit_val = triggered.iloc[0]['ic_cost'] if len(triggered) else m.iloc[-1]['ic_cost']
                row[f'stop{mult}_pnl'] = (net_credit - exit_val) * MULT

            rows.append(row)
            n_done += 1
            if n_done % 100 == 0:
                print(f'{symbol} {day}: {n_done} done', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_stop_retest.csv', index=False)

    for sym in ('SPX', 'QQQ'):
        d = df[df.symbol == sym]
        print(f'\n=== {sym} (n={len(d)}) ===')
        for label in ['nostop'] + [f'stop{m}' for m in STOP_MULTS]:
            col = f'{label}_pnl'
            pnl = d[col]
            gross_p = pnl[pnl > 0].sum()
            gross_l = -pnl[pnl < 0].sum()
            pf = gross_p / gross_l if gross_l else float('inf')
            print(f'  {label:8s}: win={(pnl>0).mean()*100:5.1f}% sum$={pnl.sum():+10.0f} '
                  f'worst=${pnl.min():9.0f} PF={pf:.2f}')
    print('\nelapsed', time.time() - t0)
