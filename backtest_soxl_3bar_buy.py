"""
SOXL 3-bar 30-min structure breakout, buy-side.

Three consecutive 30-min bars with rising lows (bar[i].low > bar[i-1].low
> bar[i-2].low) = an "up" structure; three consecutive 30-min bars with
falling highs (bar[i].high < bar[i-1].high < bar[i-2].high) = a "down"
structure. Signal fires the first time price (1-min close) breaks the
3rd bar's high (up structure) or low (down structure) after that bar's
30-min window closes. One trade per day -- the first valid
pattern-then-breakout combo found scanning forward through the session.

Up signal -> buy ATM call. Down signal -> buy ATM put. Friday-only (SOXL
has no daily 0DTE), same-day expiry, same convention as the other SOXL
scripts in this project. Reuses the underlying bars already cached by
backtest_soxl_fade_buy.py / backtest_soxl_cci_buy.py
(/tmp/soxl_spot_cache) -- only new option-leg fetches are needed.

This script only finds entries (no profit-target exit yet) -- run
sweep_soxl_3bar_target.py afterward to sweep the exit target using the
cached option data this leaves behind.

New files only. Run: python3 backtest_soxl_3bar_buy.py
"""
import json
import time
import urllib.request
import urllib.parse
import csv
import logging
import sys
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

OUT_CSV = Path('trades_soxl_3bar_entries.csv')
SPOT_CACHE_DIR = Path('/tmp/soxl_spot_cache')
OPT_CACHE_DIR = Path('/tmp/soxl_3bar_opt_cache')
TOKEN_FILE = Path('live/owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
STRIKE_INCR = 1.0
START = '2024-10-18'
END = '2026-11-21'
RTH_START = '09:30'
RTH_END = '16:00'
BAR_MINUTES = 30
SIGNAL_CUTOFF = '15:30'
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_soxl_3bar_buy.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('soxl3bar')


def owl_get_bars(symbol_or_occ, day, retries=5):
    token = TOKEN_FILE.read_text().strip()
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    params = {'symbol': symbol_or_occ, 'period': '1m', 'from': day, 'to': tomorrow, 'limit': 5000}
    url = f'{BASE}/api/v1/user/bars?' + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read()).get('bars', [])
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'owl_get_bars failed for {symbol_or_occ} {day}: {last}')


def occ_symbol(day, right, strike):
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:SOXL{yymmdd}{right}{int(round(strike * 1000)):08d}'


def minute_rows_on_day(bars, day):
    """Time-sorted (hhmm, h, l, c) for one calendar day."""
    rows = []
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        rows.append((d.strftime('%H:%M'), b['h'], b['l'], b['c']))
    rows.sort(key=lambda r: r[0])
    return rows


def close_map_on_day(bars, day):
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def cached_spot_raw(day):
    SPOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    f = SPOT_CACHE_DIR / f'SOXL_{day}.json'
    if f.exists():
        return json.loads(f.read_text())
    bars = owl_get_bars('SOXL', day)
    f.write_text(json.dumps(bars))
    return bars


def cached_option(day, right, strike):
    OPT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = f'{day}_{right}_{strike}'.replace('.', 'p')
    f = OPT_CACHE_DIR / f'{key}.json'
    if f.exists():
        bars = json.loads(f.read_text())
    else:
        bars = owl_get_bars(occ_symbol(day, right, strike), day)
        f.write_text(json.dumps(bars))
    return close_map_on_day(bars, day)


def find_atm_contract(day, right, spot):
    base = round(spot / STRIKE_INCR) * STRIKE_INCR
    for offset in [0, -1, 1, -2, 2, -3, 3]:
        strike = base + offset * STRIKE_INCR
        by_minute = cached_option(day, right, strike)
        if by_minute:
            return strike, by_minute
    return None, None


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def build_30min_bars(minute_rows):
    """Aggregate 1-min (hhmm,h,l,c) rows into 30-min RTH bars, keyed by the
    bar's OWN start time, with the bar's own high/low/close plus the
    window's end time (so the breakout scan knows when to start watching)."""
    rth = [r for r in minute_rows if RTH_START <= r[0] <= RTH_END]
    bars = []
    start_min = _mins(RTH_START)
    while True:
        bar_start = start_min
        bar_end = bar_start + BAR_MINUTES
        lo_t = f'{bar_start // 60:02d}:{bar_start % 60:02d}'
        hi_t = f'{bar_end // 60:02d}:{bar_end % 60:02d}'
        window = [r for r in rth if lo_t <= r[0] < hi_t]
        if window:
            bars.append({'start': lo_t, 'end': hi_t, 'high': max(r[1] for r in window),
                         'low': min(r[2] for r in window), 'close': window[-1][3]})
        start_min = bar_end
        if start_min >= _mins(RTH_END):
            break
    return bars


def find_pattern_and_breakout(bars30, minute_rows):
    """First valid 3-bar pattern (checked in order) + first subsequent
    1-min close breaking the 3rd bar's level. Returns
    (pattern_type, breakout_time, breakout_level) or (None, None, None)."""
    minute_close = {r[0]: r[3] for r in minute_rows}
    for i in range(2, len(bars30)):
        a, b, c = bars30[i - 2], bars30[i - 1], bars30[i]
        pattern_type, level = None, None
        if c['low'] > b['low'] > a['low']:
            pattern_type, level = 'up', c['high']
        elif c['high'] < b['high'] < a['high']:
            pattern_type, level = 'down', c['low']
        if pattern_type is None:
            continue

        watch_times = sorted(t for t in minute_close if c['end'] <= t <= SIGNAL_CUTOFF)
        for t in watch_times:
            px = minute_close[t]
            if pattern_type == 'up' and px > level:
                return pattern_type, t, level
            if pattern_type == 'down' and px < level:
                return pattern_type, t, level
    return None, None, None


def all_fridays(start, end):
    cur = datetime.strptime(start, '%Y-%m-%d').date()
    endd = datetime.strptime(end, '%Y-%m-%d').date()
    cur += timedelta(days=(4 - cur.weekday()) % 7)
    out = []
    while cur < endd:
        out.append(cur.isoformat())
        cur += timedelta(days=7)
    return out


def price_at_or_after(by_minute, hhmm):
    for t in sorted(by_minute):
        if t >= hhmm:
            return by_minute[t], t
    return None, None


def main():
    fridays = all_fridays(START, END)
    log.info(f'{len(fridays)} Fridays to test, {START}..{END}.')

    rows_out = []
    n_skip_norange, n_skip_nopattern = 0, 0

    for day in fridays:
        raw = cached_spot_raw(day)
        minute_rows = minute_rows_on_day(raw, day)
        if len(minute_rows) < 60:
            n_skip_norange += 1
            continue

        bars30 = build_30min_bars(minute_rows)
        pattern_type, breakout_t, level = find_pattern_and_breakout(bars30, minute_rows)
        if pattern_type is None:
            n_skip_nopattern += 1
            continue

        close_map = {r[0]: r[3] for r in minute_rows}
        entry_spot = close_map.get(breakout_t)
        right = 'C' if pattern_type == 'up' else 'P'
        strike, opt_map = find_atm_contract(day, right, entry_spot)
        if strike is None:
            rows_out.append({'day': day, 'pattern_type': pattern_type, 'breakout_time': breakout_t,
                              'breakout_level': level, 'right': right, 'strike': None, 'entry_time': None,
                              'entry_price': None})
            continue

        entry_price, entry_t = price_at_or_after(opt_map, breakout_t)
        rows_out.append({'day': day, 'pattern_type': pattern_type, 'breakout_time': breakout_t,
                          'breakout_level': level, 'right': right, 'strike': strike, 'entry_time': entry_t,
                          'entry_price': entry_price})
        log.info(f'{day}: {pattern_type} structure, breakout @ {breakout_t} (level={level:.2f}) -> '
                  f'buy {right}{strike} @ {entry_t}={entry_price}')
        time.sleep(0.1)

    with open(OUT_CSV, 'w', newline='') as f:
        fieldnames = ['day', 'pattern_type', 'breakout_time', 'breakout_level', 'right', 'strike',
                      'entry_time', 'entry_price']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows_out)

    log.info(f'DONE. {len(fridays)} Fridays: {len(rows_out)} entries found, '
             f'{n_skip_norange} skipped (no data), {n_skip_nopattern} skipped (no pattern+breakout by '
             f'{SIGNAL_CUTOFF}).')


if __name__ == '__main__':
    main()
