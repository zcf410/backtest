"""
Exact copy of ic_delta010_realgex.py (current main-sleeve strategy: SPX real-GEX
checkpoint escalation, QQQ fixed entry, delta 0.10, width 50/10, zero-out/EOD
exit) with ONE change per the user's request: the whole anchor time shifts by
30 minutes. SPX's checkpoint escalation becomes 10:30/11:00/11:30/12:00/12:30
(was 10:00-12:00); QQQ's fixed entry becomes 10:30 (was 10:00). Everything else
-- delta, width, exit rule, GEX source -- is identical.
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
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

WIDTH_BY_SYM = {'SPX': 50.0, 'QQQ': 10.0}
USE_GEX = {'SPX': True, 'QQQ': False}
ic_final.TARGET_DELTA = 0.10

CACHE_DIR = Path('owl_gex_cache/owl_gex_cache_20261128/kronos_wall3_v2_SPX')
GEX_CHECKPOINTS = ['10:30', '11:00', '11:30', '12:00', '12:30']
QQQ_ENTRY_TIME = '10:30'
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
        rows.append({'min': dt.hour * 60 + dt.minute, 'net': d['net'][i]})
    return rows


def nearest_row(rows, hhmm):
    target = mins(hhmm)
    return min(rows, key=lambda r: abs(r['min'] - target))


def find_gex_positive_entry_real(day_df, day):
    gex_rows = load_gex_day(day)
    if gex_rows is None:
        return None
    for cp in GEX_CHECKPOINTS:
        bars = day_df.between_time(cp, cp)
        if bars.empty:
            continue
        row = nearest_row(gex_rows, cp)
        if row['net'] is not None and row['net'] > 0:
            return bars.index[0], bars.iloc[0]['o'], row['net']
    return None


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        ic_final.WIDTH = WIDTH_BY_SYM[symbol]
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done, n_skip_gex, n_no_cache = 0, 0, 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue

            if USE_GEX[symbol]:
                found = find_gex_positive_entry_real(day_df, day)
                if found is None:
                    if load_gex_day(day) is None:
                        n_no_cache += 1
                    else:
                        n_skip_gex += 1
                    continue
                entry_t, spot, _ = found
            else:
                bars = day_df.between_time(QQQ_ENTRY_TIME, QQQ_ENTRY_TIME)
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
                print(f'{symbol} {day}: {n_done} done, {n_skip_gex} gex-skipped, {n_no_cache} no-cache', flush=True)
        print(f'{symbol} TOTAL: {n_done} entries, {n_skip_gex} gex-skipped, {n_no_cache} no-cache, of {len(days)} days', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('sweep_1030_escalation_realgex.csv', index=False)
    for sym in ('SPX', 'QQQ'):
        d = df[df.symbol == sym]
        n = len(d)
        gp = d.pnl_dollar[d.pnl_dollar > 0].sum()
        gl = -d.pnl_dollar[d.pnl_dollar <= 0].sum()
        pf = gp / gl if gl else float('inf')
        print(f"{sym}: n={n} win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} "
              f"worst=${d.pnl_dollar.min():.0f} PF={pf:.2f}")
    print('elapsed', time.time() - t0)
