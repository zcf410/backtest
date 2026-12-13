"""
Full local-DB history (2024-10-16 to 2026-10-23), SPX only, delta 0.10, width 50:
same checkpoint-escalation GEX entry gate as the current live config (and as
ic_delta010_fixed.csv / ic_gex_backtest.py), but with continuous GEX
monitoring added after entry -- if the SAME home-grown volume-proxy GEX
(compute_gex, +/-5% strike band) goes <=0 at any MONITOR_STEP_MIN-spaced check
after entry, flatten immediately at that minute's combined ic_cost instead of
waiting for zero-out or EOD. Zero-out take-profit still applies continuously
in between GEX checks (whichever fires first, in time order, wins).

This is the PROXY-based version (fast, local DB, no API calls/rate limits) --
run first per the user's "both" choice, to be directionally useful today. See
ic_full_history_gex_monitor_realgex.py for the slow, rate-limited rebuild using
OWL's real /gex_walls series once that background fetch finishes (that one is
paced at <20 new-days/hour per OWL's own quota and will take about a day).

Baseline for comparison: ic_delta010_fixed.csv's SPX rows (same entry gate,
gate-only, no monitoring) -- already computed in an earlier session.
"""
import sys
import time
import json
import sqlite3
import pandas as pd
sys.path.insert(0, '.')
from ic_lib import DB, SYMBOLS, NY, load_underlying, day_opt_frame
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_gex_backtest import compute_gex, CHECKPOINTS

ic_final.WIDTH = 50.0
ic_final.TARGET_DELTA = 0.10

MONITOR_STEP_MIN = 10
EOD_CUTOFF = '15:45'


def mins(hhmm):
    h, mm = hhmm.split(':')
    return int(h) * 60 + int(mm)


def run():
    con = sqlite3.connect(DB)
    symbol = 'SPX'
    und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
    days = sorted(und.day.unique())
    rows = []
    n_done, n_skip_gex, n_other = 0, 0, 0

    for day in days:
        day_df = und[und.day == day].set_index('t')
        odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
        if odf.empty:
            n_other += 1
            continue

        entry_found = None
        for cp in CHECKPOINTS:
            bars = day_df.between_time(cp, cp)
            if bars.empty:
                continue
            spot = bars.iloc[0]['o']
            t = bars.index[0]
            gex = compute_gex(spot, t, odf)
            if gex is not None and gex > 0:
                entry_found = (t, spot, gex, cp)
                break
        if entry_found is None:
            n_skip_gex += 1
            rows.append({'day': day, 'status': 'gex_skip'})
            continue
        entry_t, spot, entry_gex, cp = entry_found
        entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)

        pos = build_entry(symbol, day, spot, entry_t, entry_ts, odf)
        if pos is None:
            n_other += 1
            rows.append({'day': day, 'status': 'no_pos', 'entry_time': cp})
            continue
        m = fetch_merged_path(con, symbol, day, entry_ts, pos)
        if m is None or m.empty:
            n_other += 1
            rows.append({'day': day, 'status': 'no_path'})
            continue

        entry_min = mins(cp)
        eod_min = mins(EOD_CUTOFF)
        marks = []
        tt = entry_min + MONITOR_STEP_MIN
        while tt <= eod_min:
            marks.append(tt)
            tt += MONITOR_STEP_MIN
        checked = set()

        exit_val, exit_reason, exit_ts = None, None, None
        for _, row in m.iterrows():
            cost = row['ic_cost']
            if cost <= ZERO_OUT_THRESH:
                exit_val, exit_reason, exit_ts = max(cost, 0.0), 'zeroed_out', row['ts']
                break
            row_dt = pd.Timestamp(row['ts'], unit='ms', tz='UTC').tz_convert(NY)
            row_min = row_dt.hour * 60 + row_dt.minute
            due = sorted(mk for mk in marks if mk <= row_min and mk not in checked)
            stopped = False
            for mk in due:
                checked.add(mk)
                hh = f"{mk // 60:02d}:{mk % 60:02d}"
                bars2 = day_df.between_time(hh, hh)
                if bars2.empty:
                    continue
                spot2, t2 = bars2.iloc[0]['o'], bars2.index[0]
                gex2 = compute_gex(spot2, t2, odf)
                if gex2 is not None and gex2 <= 0:
                    exit_val, exit_reason, exit_ts = max(cost, 0.0), 'gex_stop', row['ts']
                    stopped = True
                    break
            if stopped:
                break
        if exit_val is None:
            last = m.iloc[-1]
            exit_val, exit_reason, exit_ts = max(last['ic_cost'], 0.0), 'eod', last['ts']

        pnl_dollar = (pos['net_credit'] - exit_val) * MULT
        rows.append({
            'day': day, 'status': 'traded', 'symbol': symbol, 'entry_time': cp, 'entry_gex': entry_gex,
            'spot': pos['spot'], 'short_call': pos['short_call'], 'long_call': pos['long_call'],
            'short_put': pos['short_put'], 'long_put': pos['long_put'], 'net_credit': pos['net_credit'],
            'exit_val': exit_val, 'exit_reason': exit_reason,
            'pnl_dollar': pnl_dollar, 'pnl_pct': (pos['net_credit'] - exit_val) / pos['net_credit'] * 100,
            'hit_target': exit_reason == 'zeroed_out',
        })
        n_done += 1
        if n_done % 50 == 0:
            print(f'{day}: {n_done} entries, {n_skip_gex} gex-skipped, {n_other} other', flush=True)

    con.close()
    print(f'TOTAL: {n_done} entries, {n_skip_gex} gex-skipped, {n_other} other of {len(days)} days')
    with open('ic_full_history_gex_monitor.json', 'w') as f:
        json.dump(rows, f, indent=2, default=str)
    pd.DataFrame([r for r in rows if r['status'] == 'traded']).to_csv('ic_full_history_gex_monitor.csv', index=False)

    traded = [r for r in rows if r['status'] == 'traded']
    n = len(traded)
    wins = [r for r in traded if r['pnl_dollar'] > 0]
    gp = sum(r['pnl_dollar'] for r in wins)
    gl = -sum(r['pnl_dollar'] for r in traded if r['pnl_dollar'] <= 0)
    pf = gp / gl if gl else float('inf')
    total = sum(r['pnl_dollar'] for r in traded)
    worst = min(r['pnl_dollar'] for r in traded)
    n_stopped = sum(1 for r in traded if r['exit_reason'] == 'gex_stop')
    print(f"\nSPX full-history (proxy GEX entry-gate + continuous monitor-stop): n={n} "
          f"win={len(wins)/n*100:.1f}% sum$={total:+.0f} worst=${worst:.0f} PF={pf:.2f} "
          f"({n_stopped} stopped out by GEX)")


if __name__ == '__main__':
    t0 = time.time()
    run()
    print('elapsed', time.time() - t0)
