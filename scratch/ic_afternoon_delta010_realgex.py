"""
Same as ic_afternoon_delta010_gex.py (13:00 entry, SPX GEX-gated one-shot at
13:00, QQQ unfiltered), but SPX's GEX comes from the real historical cache
(owl_gex_cache_20261128/kronos_wall3_v2_SPX) instead of the hand-rolled
volume-proxy -- same swap already applied to the main 10:00 sleeve in
ic_delta010_realgex.py. Checked once at 13:00 (this sleeve has exactly one
entry time, no checkpoint escalation).
"""
import sys
import time
import json
import gzip
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import sqlite3
import pandas as pd
sys.path.insert(0, '.')
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame
from ic_afternoon_delta010 import build_entry, fetch_merged_path, ENTRY_TIME_STR, WIDTH, ZERO_OUT_THRESH, MULT

USE_GEX = {'SPX': True, 'QQQ': False}
CACHE_DIR = Path('owl_gex_cache/owl_gex_cache_20261128/kronos_wall3_v2_SPX')
UTC = ZoneInfo('UTC')
NY_TZ = ZoneInfo('America/New_York')


def mins(hhmm):
    h, mm = hhmm.split(':')
    return int(h) * 60 + int(mm)


def real_gex_at(day, hhmm):
    f = CACHE_DIR / f'{day}.json.gz'
    if not f.exists():
        return None
    d = json.load(gzip.open(f))
    target = mins(hhmm)
    best, best_diff = None, None
    for i, ts in enumerate(d['t']):
        dt = datetime.fromtimestamp(ts, tz=UTC).astimezone(NY_TZ)
        diff = abs((dt.hour * 60 + dt.minute) - target)
        if best_diff is None or diff < best_diff:
            best_diff, best = diff, d['net'][i]
    return best


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done, n_skip, n_skip_gex, n_no_cache = 0, 0, 0, 0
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

            if USE_GEX[symbol]:
                gex = real_gex_at(day, ENTRY_TIME_STR)
                if gex is None:
                    n_no_cache += 1
                    continue
                if gex <= 0:
                    n_skip_gex += 1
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
                print(f'{symbol} {day}: {n_done} done, {n_skip} skipped, {n_skip_gex} gex-skipped, {n_no_cache} no-cache', flush=True)
        print(f'{symbol} TOTAL: {n_done} entries, {n_skip} skipped, {n_skip_gex} gex-skipped, {n_no_cache} no-cache of {len(days)} days', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_afternoon_delta010_realgex.csv', index=False)
    for sym in ('SPX', 'QQQ'):
        d = df[df.symbol == sym]
        n = len(d)
        gross_p = d.pnl_dollar[d.pnl_dollar > 0].sum()
        gross_l = -d.pnl_dollar[d.pnl_dollar < 0].sum()
        pf = gross_p / gross_l if gross_l else float('inf')
        print(f"{sym}: n={n} win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} worst=${d.pnl_dollar.min():.0f} PF={pf:.2f}")
    print('elapsed', time.time() - t0)
