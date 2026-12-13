import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_gex_backtest import compute_gex, CHECKPOINTS as ENTRY_CHECKPOINTS
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

# Matches current live config (trade_ic.py): SPX width 50, QQQ width 10, SPX entry
# gated on GEX turning positive (checkpoints 10:00-12:00), QQQ fixed 10:00 entry.
WIDTH_BY_SYM = {'SPX': 50.0, 'QQQ': 10.0}
USE_GEX_ENTRY = {'SPX': True, 'QQQ': False}

# After entry, re-check GEX every 30 min. If it flips <=0 before either zero-out or
# EOD would have closed the trade anyway, exit right there instead of holding.
EXIT_CHECKPOINTS = ["10:30", "11:00", "11:30", "12:00", "12:30", "13:00",
                     "13:30", "14:00", "14:30", "15:00", "15:30"]


def find_gex_positive_entry(day_df, odf):
    for cp in ENTRY_CHECKPOINTS:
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
        ic_final.WIDTH = WIDTH_BY_SYM[symbol]
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done = 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue

            if USE_GEX_ENTRY[symbol]:
                found = find_gex_positive_entry(day_df, odf)
                if found is None:
                    continue
                entry_t, spot, entry_gex = found
            else:
                bars = day_df.between_time("10:00", "10:00")
                if bars.empty:
                    continue
                spot = bars.iloc[0]['o']
                entry_t = bars.index[0]
                entry_gex = None

            entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)
            pos = build_entry(symbol, day, spot, entry_t, entry_ts, odf)
            if pos is None:
                continue
            m = fetch_merged_path(con, symbol, day, entry_ts, pos)
            if m is None or m.empty:
                continue

            # baseline: zero-out else EOD (what the strategy actually does today)
            hit = m[m.ic_cost <= ZERO_OUT_THRESH]
            if len(hit):
                base_exit_val, base_reason, zero_out_ts = hit.iloc[0]['ic_cost'], 'zero_out', hit.iloc[0]['ts']
            else:
                base_exit_val, base_reason, zero_out_ts = m.iloc[-1]['ic_cost'], 'eod', None
            base_pnl = (pos['net_credit'] - base_exit_val) * MULT

            # gex-flip-negative early exit: first post-entry checkpoint where recomputed
            # GEX <= 0, as long as that's before the position would've zeroed out anyway
            gex_exit_val, gex_exit_t, gex_val_at_exit = None, None, None
            for cp in EXIT_CHECKPOINTS:
                bars_cp = day_df.between_time(cp, cp)
                if bars_cp.empty:
                    continue
                t_cp = bars_cp.index[0]
                if t_cp <= entry_t:
                    continue
                ts_cp = int(t_cp.tz_convert('UTC').timestamp() * 1000)
                if zero_out_ts is not None and ts_cp >= zero_out_ts:
                    break
                spot_cp = bars_cp.iloc[0]['o']
                gex_cp = compute_gex(spot_cp, t_cp, odf)
                if gex_cp is not None and gex_cp <= 0:
                    row = m[m.ts >= ts_cp]
                    if row.empty:
                        continue
                    gex_exit_val = row.iloc[0]['ic_cost']
                    gex_exit_t = cp
                    gex_val_at_exit = gex_cp
                    break

            if gex_exit_val is not None:
                final_exit_val, final_reason = gex_exit_val, 'gex_flip_negative'
            else:
                final_exit_val, final_reason = base_exit_val, base_reason
            final_pnl = (pos['net_credit'] - final_exit_val) * MULT

            rows.append(dict(day=day, symbol=symbol, entry_time=entry_t.strftime('%H:%M'),
                              net_credit=pos['net_credit'],
                              base_exit_val=base_exit_val, base_reason=base_reason, base_pnl=base_pnl,
                              gex_exit_t=gex_exit_t, gex_val_at_exit=gex_val_at_exit,
                              final_exit_val=final_exit_val, final_reason=final_reason, final_pnl=final_pnl))
            n_done += 1
            if n_done % 50 == 0:
                print(f'{symbol} {day}: {n_done} entries done', flush=True)
        print(f'{symbol} TOTAL: {n_done} entries of {len(days)} days', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_gex_exit_test.csv', index=False)
    for sym in ['SPX', 'QQQ']:
        d = df[df.symbol == sym]
        n_triggered = (d.final_reason == 'gex_flip_negative').sum()
        gross_p = d.base_pnl[d.base_pnl > 0].sum()
        gross_l = -d.base_pnl[d.base_pnl < 0].sum()
        pf_base = gross_p / gross_l if gross_l else float('inf')
        gross_p2 = d.final_pnl[d.final_pnl > 0].sum()
        gross_l2 = -d.final_pnl[d.final_pnl < 0].sum()
        pf_final = gross_p2 / gross_l2 if gross_l2 else float('inf')
        print(f"\n=== {sym} (n={len(d)}, gex-flip-exit triggered on {n_triggered} days) ===")
        print(f"  baseline : win={(d.base_pnl>0).mean()*100:.1f}% sum$={d.base_pnl.sum():+.0f} worst=${d.base_pnl.min():.0f} PF={pf_base:.2f}")
        print(f"  gex-exit : win={(d.final_pnl>0).mean()*100:.1f}% sum$={d.final_pnl.sum():+.0f} worst=${d.final_pnl.min():.0f} PF={pf_final:.2f}")
        if n_triggered:
            trig = d[d.final_reason == 'gex_flip_negative']
            delta = (trig.final_pnl - trig.base_pnl)
            print(f"  on the {n_triggered} triggered days: avg pnl delta vs baseline = ${delta.mean():+.1f}, "
                  f"helped {len(delta[delta>0])}/{n_triggered} days, sum delta=${delta.sum():+.0f}")
    print('\nelapsed', time.time() - t0)
