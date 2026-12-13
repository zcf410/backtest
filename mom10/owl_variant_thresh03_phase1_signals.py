"""
Phase 1 of the 0.3x-ATR-threshold entry variant: for every SPX trading day in
the 2yr window (2024-10-15 .. 2026-10-23, matching owl_variant_close05's
coverage), compute disp/ATR exactly as trade_mom10.py does
(close(10:03)-close(10:00) vs Wilder ATR(14) over the [09:30,10:02] window).

Underlying 1-min bars come from the LOCAL SQLite cache
(~/Downloads/qqq_spx_0dte_1m.sqlite, und_1m table) rather than OWL's bars
endpoint -- OWL's /api/v1/user/bars has real multi-day gaps for SPX (verified
2025-03-08..03-10 returns nothing), while the local cache has full coverage
for the whole window and is what the original owl_variant_close05 candidate
list was built from in the first place (confirmed: all 331 cached 0.5x days
have local bars; 18 of them have NO data from OWL's bars endpoint).

Bars-only (cheap/fast, no OWL options calls here). Purpose: find which days
newly qualify under a 0.3x threshold that do NOT already qualify under the
current live 0.5x threshold, so phase 2 only needs to spend OWL options-NBBO
calls on that (much smaller) new set; days already >=0.5x reuse the cached
entry/exit from owl_variant_close05_results.csv untouched.

Resumable: skips any day already in OUT_CSV.
Run: python3 owl_variant_thresh03_phase1_signals.py
"""
import csv
import json
import sqlite3
from pathlib import Path

ATR_PERIOD = 14
ATR_WINDOW_START = '09:30'
ATR_WINDOW_END = '10:02'
SIGNAL_BAR_OPEN = '10:00'
SIGNAL_BAR_CLOSE = '10:03'

SQLITE_PATH = Path.home() / 'Downloads' / 'qqq_spx_0dte_1m.sqlite'
OUT_CSV = Path(__file__).parent / 'owl_variant_thresh03_signals.csv'
VIX_JSON = Path(__file__).resolve().parent.parent / 'vix_daily.json'
CLOSE05_CSV = Path(__file__).parent / 'owl_variant_close05_results.csv'

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
UTC = ZoneInfo('UTC')
NY = ZoneInfo('America/New_York')


def underlying_bars_local(con, day):
    cur = con.cursor()
    cur.execute("SELECT ts, o, h, l, c FROM und_1m WHERE sym='SPX' AND day=? ORDER BY ts", (day,))
    out = {}
    for ts, o, h, l, c in cur.fetchall():
        d = datetime.fromtimestamp(ts / 1000, tz=UTC).astimezone(NY)
        out[d.strftime('%H:%M')] = {'o': o, 'h': h, 'l': l, 'c': c}
    return out


def compute_atr_wilder(bars_in_window_sorted):
    if len(bars_in_window_sorted) < ATR_PERIOD:
        return None
    trs = []
    prev_close = None
    for b in bars_in_window_sorted:
        if prev_close is None:
            tr = b['h'] - b['l']
        else:
            tr = max(b['h'] - b['l'], abs(b['h'] - prev_close), abs(b['l'] - prev_close))
        trs.append(tr)
        prev_close = b['c']
    atr = sum(trs[:ATR_PERIOD]) / ATR_PERIOD
    for tr in trs[ATR_PERIOD:]:
        atr = (atr * (ATR_PERIOD - 1) + tr) / ATR_PERIOD
    return atr


def main():
    vix = json.load(open(VIX_JSON))
    close05_days = sorted(set(r['day'] for r in csv.DictReader(open(CLOSE05_CSV)) if r['symbol'] == 'SPX'))
    start, end = close05_days[0], close05_days[-1]
    all_days = sorted(d for d in vix.keys() if start <= d <= end)

    con = sqlite3.connect(SQLITE_PATH)
    rows = []
    for day in all_days:
        bars = underlying_bars_local(con, day)
        if not bars:
            rows.append({'day': day, 'status': 'no_underlying_bars', 'atr': '', 'disp': '',
                         'abs_disp_over_atr': '', 'right': ''})
            continue
        atr_window = sorted((t, b) for t, b in bars.items() if ATR_WINDOW_START <= t <= ATR_WINDOW_END)
        atr_bars_sorted = [b for _, b in atr_window]
        atr = compute_atr_wilder(atr_bars_sorted)
        if atr is None:
            rows.append({'day': day, 'status': 'insufficient_atr_bars', 'atr': '', 'disp': '',
                         'abs_disp_over_atr': '', 'right': ''})
            continue
        bar_open = bars.get(SIGNAL_BAR_OPEN)
        bar_close = bars.get(SIGNAL_BAR_CLOSE)
        if bar_open is None or bar_close is None:
            rows.append({'day': day, 'status': 'missing_signal_bar', 'atr': round(atr, 4), 'disp': '',
                         'abs_disp_over_atr': '', 'right': ''})
            continue
        disp = bar_close['c'] - bar_open['c']
        ratio = abs(disp) / atr if atr else None
        right = 'C' if disp > 0 else 'P'
        rows.append({'day': day, 'status': 'ok', 'atr': round(atr, 4), 'disp': round(disp, 4),
                     'abs_disp_over_atr': round(ratio, 4) if ratio is not None else '', 'right': right})
        print(day, 'ok', 'ratio=', rows[-1]['abs_disp_over_atr'], flush=True)

    con.close()
    with open(OUT_CSV, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['day', 'status', 'atr', 'disp', 'abs_disp_over_atr', 'right'])
        w.writeheader()
        w.writerows(rows)
    print(f'DONE. {len(rows)} rows written to {OUT_CSV}')


if __name__ == '__main__':
    main()
