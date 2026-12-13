"""
Full local-DB history (2024-10-16 to 2026-10-23), SPX only, delta 0.10, width
50 -- rebuilds ic_full_history_gex_monitor.py using REAL GEX from the provided
cache (owl_gex_cache/owl_gex_cache_20261128/kronos_wall3_v2_SPX/<day>.json.gz)
instead of the hand-rolled volume-proxy, which was already shown to disagree
with OWL's own number on at least one critical day (2026-11-19 gate decision).

Cache methodology (per its README): 0DTE, strikes within +/-5% of spot, BS
gamma with a FIXED sigma=0.20 (not IV-solved per strike), volume-weighted (not
OI-weighted) -- same family as the live gex_walls endpoint (confirmed: same
sign, different absolute units -- this cache stores raw dollar gamma exposure,
the live API's 'net' field is normalized to "$B per 1% move", but the SIGN,
which is all the entry/exit decision depends on, matches). Only the SIGN of
'net' is used here, exactly as the live bot and all prior GEX-filter logic in
this project does.

Produces two results for comparison, both using this same real GEX source:
  A) entry-gate only (checkpoint escalation 10:00-12:00, sticky-positive)
  B) entry-gate + continuous monitor-stop (every 3-min cache bar after entry;
     exit immediately the first time 'net' <=0, unless zero-out fires first)

Option prices/P&L still come from the local SQLite DB (opt_1m), via the
existing build_entry/fetch_merged_path from ic_final.py -- only the GEX source
changes.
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
        rows.append({'hhmm': dt.strftime('%H:%M'), 'min': dt.hour * 60 + dt.minute, 'net': d['net'][i]})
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
        gex_after = [r for r in gex_rows if entry_min < r['min'] <= eod_min]

        hit = m[m.ic_cost <= ZERO_OUT_THRESH]
        if len(hit):
            exit_val_a, reason_a = hit.iloc[0]['ic_cost'], 'zeroed_out'
        else:
            exit_val_a, reason_a = m.iloc[-1]['ic_cost'], 'eod'
        exit_val_a = max(exit_val_a, 0.0)

        exit_val_b, reason_b = None, None
        checked = set()
        for _, row in m.iterrows():
            cost = row['ic_cost']
            if cost <= ZERO_OUT_THRESH:
                exit_val_b, reason_b = max(cost, 0.0), 'zeroed_out'
                break
            row_dt = pd.Timestamp(row['ts'], unit='ms', tz='UTC').tz_convert(NY_TZ)
            row_min = row_dt.hour * 60 + row_dt.minute
            due = [r for r in gex_after if r['min'] <= row_min and r['min'] not in checked]
            stopped = False
            for r in due:
                checked.add(r['min'])
                if r['net'] is not None and r['net'] <= 0:
                    exit_val_b, reason_b = max(cost, 0.0), 'gex_stop'
                    stopped = True
                    break
            if stopped:
                break
        if exit_val_b is None:
            exit_val_b, reason_b = max(m.iloc[-1]['ic_cost'], 0.0), 'eod'

        pnl_a = (pos['net_credit'] - exit_val_a) * MULT
        pnl_b = (pos['net_credit'] - exit_val_b) * MULT
        rows_out.append({
            'day': day, 'status': 'traded', 'entry_time': entry_time, 'entry_gex': entry_gex,
            'net_credit': pos['net_credit'],
            'exit_val_a': exit_val_a, 'reason_a': reason_a, 'pnl_a': pnl_a,
            'exit_val_b': exit_val_b, 'reason_b': reason_b, 'pnl_b': pnl_b,
        })
        n_done += 1
        if n_done % 50 == 0:
            print(f'{day}: {n_done} entries, {n_skip_gex} gex-skipped, {n_nogexdata} no-cache, {n_other} other', flush=True)

    con.close()
    print(f'TOTAL: {n_done} entries, {n_skip_gex} gex-skipped, {n_nogexdata} no-cache-data, {n_other} other of {len(days)} days')
    with open('ic_full_history_realgex_monitor.json', 'w') as f:
        json.dump(rows_out, f, indent=2, default=str)

    def summarize(key, label):
        traded = [r for r in rows_out if r['status'] == 'traded' and r.get(key) is not None and r[key] == r[key]]
        n = len(traded)
        if n == 0:
            print(f'{label}: no trades')
            return
        wins = [r for r in traded if r[key] > 0]
        gp = sum(r[key] for r in wins)
        gl = -sum(r[key] for r in traded if r[key] <= 0)
        pf = gp / gl if gl else float('inf')
        total = sum(r[key] for r in traded)
        worst = min(r[key] for r in traded)
        print(f"{label}: n={n} win={len(wins)/n*100:.1f}% sum$={total:+.0f} worst=${worst:.0f} PF={pf:.2f}")

    summarize('pnl_a', 'SPX full-history -- real GEX entry-gate only')
    summarize('pnl_b', 'SPX full-history -- real GEX entry-gate + continuous monitor-stop')


if __name__ == '__main__':
    t0 = time.time()
    run()
    print('elapsed', time.time() - t0)
