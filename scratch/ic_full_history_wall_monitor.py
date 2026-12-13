"""
Full local-DB history (2024-10-16 to 2026-10-23), SPX only, delta 0.10, width
50 -- same real-GEX entry gate as ic_full_history_realgex_monitor.py (checkpoint
escalation 10:00-12:00 using owl_gex_cache's real net GEX), but with a DIFFERENT
continuous-monitor exit rule, per the user's request: force-exit only when BOTH
net GEX has turned negative AND a gamma WALL has moved to a strike OUTSIDE
(beyond) our position's wings -- call_wall > long_call, or put_wall < long_put
-- not either condition alone. walls[t] = [call_wall, put_wall] is the single
biggest-GEX strike on each side at that 3-min bar (already "the big wall" by
construction -- no extra magnitude threshold needed). Zero-out take-profit
still applies continuously in between checks.

(A wall-alone version, with no net<=0 requirement, was tried first and tested
separately -- it only fired on 1 of 402 days across the full history, and that
one trigger was already too late to help (wall crossed well after net had
already gone negative and cost had already ballooned). This AND version is
tighter: net<=0 is a necessary but not sufficient condition to exit.)
"""
import sys
import time
import json
import gzip
import sqlite3
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import pandas as pd
sys.path.insert(0, '.')
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT

ic_final.WIDTH = 50.0
ic_final.TARGET_DELTA = 0.10

CACHE_DIR = Path('owl_gex_cache/owl_gex_cache_20261128/kronos_wall3_v2_SPX')
CHECKPOINTS = ['10:00', '10:30', '11:00', '11:30', '12:00']
EOD_CUTOFF = '15:45'
MONITOR_STEP_MIN = 10
UTC = ZoneInfo('UTC')
NY_TZ = ZoneInfo('America/New_York')


def mins(hhmm):
    h, mm = hhmm.split(':')
    return int(h) * 60 + int(mm)


def load_gex_day(day):
    f = CACHE_DIR / f'{day}.json.gz'
    if not f.exists():
        return None
    d = json.load(gzip.open(f))
    rows = []
    for i, ts in enumerate(d['t']):
        dt = datetime.fromtimestamp(ts, tz=UTC).astimezone(NY_TZ)
        hhmm = dt.strftime('%H:%M')
        wall = d['walls'].get(hhmm)
        rows.append({
            'hhmm': hhmm, 'min': dt.hour * 60 + dt.minute, 'net': d['net'][i],
            'call_wall': wall[0] if wall else None, 'put_wall': wall[1] if wall else None,
        })
    return rows


def nearest_row(rows, hhmm_or_min):
    target = hhmm_or_min if isinstance(hhmm_or_min, int) else mins(hhmm_or_min)
    return min(rows, key=lambda r: abs(r['min'] - target))


def run():
    con = sqlite3.connect(DB)
    symbol = 'SPX'
    und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
    days = sorted(und.day.unique())
    rows_out = []
    n_done, n_skip_gex, n_nogexdata, n_other = 0, 0, 0, 0

    for day in days:
        day_df = und[und.day == day].set_index('t')
        gex_rows = load_gex_day(day)
        if gex_rows is None:
            n_nogexdata += 1
            rows_out.append({'day': day, 'status': 'no_gex_cache'})
            continue

        entry_time, entry_gex = None, None
        for cp in CHECKPOINTS:
            r = nearest_row(gex_rows, cp)
            if r['net'] is not None and r['net'] > 0:
                entry_time, entry_gex = cp, r['net']
                break
        if entry_time is None:
            n_skip_gex += 1
            rows_out.append({'day': day, 'status': 'gex_skip'})
            continue

        bars = day_df.between_time(entry_time, entry_time)
        if bars.empty:
            n_other += 1
            rows_out.append({'day': day, 'status': 'no_underlying_bar', 'entry_time': entry_time})
            continue
        spot = bars.iloc[0]['o']
        entry_t = bars.index[0]
        entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)

        odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
        if odf.empty:
            n_other += 1
            rows_out.append({'day': day, 'status': 'no_odf'})
            continue
        pos = build_entry(symbol, day, spot, entry_t, entry_ts, odf)
        if pos is None:
            n_other += 1
            rows_out.append({'day': day, 'status': 'no_pos', 'entry_time': entry_time})
            continue
        m = fetch_merged_path(con, symbol, day, entry_ts, pos)
        if m is None or m.empty:
            n_other += 1
            rows_out.append({'day': day, 'status': 'no_path'})
            continue

        entry_min = mins(entry_time)
        eod_min = mins(EOD_CUTOFF)
        marks = []
        tt = entry_min + MONITOR_STEP_MIN
        while tt <= eod_min:
            marks.append(tt)
            tt += MONITOR_STEP_MIN
        checked = set()

        exit_val, exit_reason, wall_info = None, None, None
        for _, row in m.iterrows():
            cost = row['ic_cost']
            if cost <= ZERO_OUT_THRESH:
                exit_val, exit_reason = max(cost, 0.0), 'zeroed_out'
                break
            row_dt = pd.Timestamp(row['ts'], unit='ms', tz='UTC').tz_convert(NY_TZ)
            row_min = row_dt.hour * 60 + row_dt.minute
            due = sorted(mk for mk in marks if mk <= row_min and mk not in checked)
            stopped = False
            for mk in due:
                checked.add(mk)
                r = nearest_row(gex_rows, mk)
                cw, pw = r['call_wall'], r['put_wall']
                breach_call = cw is not None and cw > pos['long_call']
                breach_put = pw is not None and pw < pos['long_put']
                gex_negative = r['net'] is not None and r['net'] <= 0
                if gex_negative and (breach_call or breach_put):
                    exit_val, exit_reason = max(cost, 0.0), 'wall_stop'
                    wall_info = {'t': r['hhmm'], 'call_wall': cw, 'put_wall': pw,
                                 'long_call': pos['long_call'], 'long_put': pos['long_put']}
                    stopped = True
                    break
            if stopped:
                break
        if exit_val is None:
            last = m.iloc[-1]
            exit_val, exit_reason = max(last['ic_cost'], 0.0), 'eod'

        pnl_dollar = (pos['net_credit'] - exit_val) * MULT
        rows_out.append({
            'day': day, 'status': 'traded', 'entry_time': entry_time, 'entry_gex': entry_gex,
            'short_call': pos['short_call'], 'long_call': pos['long_call'],
            'short_put': pos['short_put'], 'long_put': pos['long_put'],
            'net_credit': pos['net_credit'], 'exit_val': exit_val, 'exit_reason': exit_reason,
            'wall_info': wall_info, 'pnl_dollar': pnl_dollar,
            'pnl_pct': (pos['net_credit'] - exit_val) / pos['net_credit'] * 100,
            'hit_target': exit_reason == 'zeroed_out',
        })
        n_done += 1
        if n_done % 50 == 0:
            print(f'{day}: {n_done} entries, {n_skip_gex} gex-skipped, {n_other} other', flush=True)

    con.close()
    print(f'TOTAL: {n_done} entries, {n_skip_gex} gex-skipped, {n_nogexdata} no-cache, {n_other} other of {len(days)} days')
    with open('ic_full_history_wall_monitor.json', 'w') as f:
        json.dump(rows_out, f, indent=2, default=str)

    traded = [r for r in rows_out if r['status'] == 'traded']
    n = len(traded)
    wins = [r for r in traded if r['pnl_dollar'] > 0]
    gp = sum(r['pnl_dollar'] for r in wins)
    gl = -sum(r['pnl_dollar'] for r in traded if r['pnl_dollar'] <= 0)
    pf = gp / gl if gl else float('inf')
    total = sum(r['pnl_dollar'] for r in traded)
    worst = min(r['pnl_dollar'] for r in traded)
    n_stopped = sum(1 for r in traded if r['exit_reason'] == 'wall_stop')
    print(f"\nSPX full-history (real GEX entry-gate + (net<=0 AND wall-outside-legs) monitor-stop): n={n} "
          f"win={len(wins)/n*100:.1f}% sum$={total:+.0f} worst=${worst:.0f} PF={pf:.2f} "
          f"({n_stopped} stopped out by a wall breaching the wing)")


if __name__ == '__main__':
    t0 = time.time()
    run()
    print('elapsed', time.time() - t0)
