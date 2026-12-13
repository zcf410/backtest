"""
Tests fixed 10:30 ET entry for SPX with a ONE-SHOT real-GEX check at 10:30
(skip the day entirely if GEX <=0 at that single checkpoint -- no escalation
to later checkpoints, same one-shot convention as the 13:00 overlay sleeve),
delta 0.10, width 50, zero-out/EOD exit. Compared against the current main
sleeve (10:00 anchored, checkpoint-escalation 10:00-12:00, real GEX --
ic_delta010_realgex.csv). QQQ is unaffected by GEX either way; its 10:30
no-GEX number already exists from sweep_main_entry_time.py.
"""
import sys, time, json, gzip
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import sqlite3
import pandas as pd
sys.path.insert(0, '.')
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

ic_final.WIDTH = 50.0
ic_final.TARGET_DELTA = 0.10
ENTRY_TIME_STR = '10:30'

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
    symbol = 'SPX'
    und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
    days = sorted(und.day.unique())
    rows, n_skip_gex, n_no_cache, n_other = [], 0, 0, 0
    for day in days:
        day_df = und[und.day == day].set_index('t')
        gex = real_gex_at(day, ENTRY_TIME_STR)
        if gex is None:
            n_no_cache += 1
            continue
        if gex <= 0:
            n_skip_gex += 1
            continue

        entry_bars = day_df.between_time(ENTRY_TIME_STR, ENTRY_TIME_STR)
        if entry_bars.empty:
            n_other += 1
            continue
        spot = entry_bars.iloc[0]['o']
        entry_t = entry_bars.index[0]
        entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)
        odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
        if odf.empty:
            n_other += 1
            continue
        pos = build_entry(symbol, day, spot, entry_t, entry_ts, odf)
        if pos is None:
            n_other += 1
            continue
        m = fetch_merged_path(con, symbol, day, entry_ts, pos)
        if m is None or m.empty:
            n_other += 1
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
                     'hit_target': exit_reason == 'zero_out', 'entry_gex': gex})
        if len(rows) % 100 == 0:
            print(f'{day}: {len(rows)} done, {n_skip_gex} gex-skipped, {n_no_cache} no-cache', flush=True)
    con.close()
    print(f'TOTAL: {len(rows)} entries, {n_skip_gex} gex-skipped, {n_no_cache} no-cache, {n_other} other of {len(days)} days')
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('sweep_1030_realgex.csv', index=False)
    n = len(df)
    gp = df.pnl_dollar[df.pnl_dollar > 0].sum()
    gl = -df.pnl_dollar[df.pnl_dollar <= 0].sum()
    pf = gp / gl if gl else float('inf')
    print(f"SPX 10:30 one-shot real-GEX: n={n} win={(df.pnl_dollar>0).mean()*100:.1f}% "
          f"sum$={df.pnl_dollar.sum():+.0f} worst=${df.pnl_dollar.min():.0f} PF={pf:.2f}")
    print('elapsed', time.time() - t0)
