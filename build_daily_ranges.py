"""
Full trading-day calendar + opening-range (09:30-11:00 ET high/low) and
15:45 ET closing spot, for SPX and QQQ across the whole ~2yr window --
needed for the opening-strangle backtest, which trades every day
regardless of whether a breakout happened (unlike the breakout-only
events in trades_fade_sized.csv).

Fetches ONE DAY AT A TIME (from=day, to=day+1) -- the same pattern proven
reliable everywhere else in this project. A first attempt using wide
~10-day date-range chunks hit OWL's server-side cache returning a STALE
response (cached=True) that silently dropped days in the middle of some
chunks -- confirmed by re-querying with a shifted `from` date, which came
back cached=False with the missing days present. Single-day queries avoid
colliding with whatever specific (symbol,from,to) tuples got stale-cached
by any session's past exploratory queries.

Cached per-day to disk, resumable. Run: python3 build_daily_ranges.py
"""
import json
import time
import urllib.request
import urllib.parse
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TOKEN_FILE = Path('live/owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
DAY_CACHE_DIR = Path('/tmp/fade_daily_range_days')
OUT_JSON = Path('daily_ranges.json')
START = '2024-10-15'
END = '2026-10-24'  # exclusive upper bound
NY = ZoneInfo('America/New_York')
SYMBOLS = ['SPX', 'QQQ']


def owl_get_bars(symbol, day, retries=5):
    token = TOKEN_FILE.read_text().strip()
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    params = {'symbol': symbol, 'period': '1m', 'from': day, 'to': tomorrow, 'limit': 5000}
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
    raise RuntimeError(f'owl_get_bars failed for {symbol} {day}: {last}')


def cached_day(symbol, day):
    DAY_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    f = DAY_CACHE_DIR / f'{symbol}_{day}.json'
    if f.exists():
        return json.loads(f.read_text())
    bars = owl_get_bars(symbol, day)
    f.write_text(json.dumps(bars))
    return bars


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def main():
    start = datetime.strptime(START, '%Y-%m-%d').date()
    end = datetime.strptime(END, '%Y-%m-%d').date()

    result = {sym: {} for sym in SYMBOLS}
    n_requests = 0

    cur = start
    while cur < end:
        if cur.weekday() >= 5:  # skip weekends outright, no point querying
            cur += timedelta(days=1)
            continue
        day_str = cur.isoformat()
        for sym in SYMBOLS:
            bars = cached_day(sym, day_str)
            n_requests += 1
            if not bars:
                continue  # holiday or no data

            rows = []
            for b in bars:
                d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
                if d.strftime('%Y-%m-%d') != day_str:
                    continue
                rows.append((d.strftime('%H:%M'), b['h'], b['l'], b['c']))
            if not rows:
                continue

            range_rows = [(h, hi, lo) for h, hi, lo, c in rows if '09:30' <= h <= '11:00']
            if not range_rows:
                continue
            range_hi = max(hi for _, hi, _ in range_rows)
            range_lo = min(lo for _, _, lo in range_rows)

            close_candidates = [(h, c) for h, hi, lo, c in rows if '15:20' <= h <= '16:10']
            if close_candidates:
                _, close = min(close_candidates, key=lambda x: abs(_mins(x[0]) - _mins('15:45')))
            else:
                close = sorted(rows, key=lambda x: x[0])[-1][3] if rows else None

            result[sym][day_str] = {'range_hi': range_hi, 'range_lo': range_lo, 'close_1545': close}

        if n_requests % 50 == 0:
            print(f'{day_str}: {n_requests} requests so far, '
                  f'SPX days={len(result["SPX"])}, QQQ days={len(result["QQQ"])}')
            OUT_JSON.write_text(json.dumps(result))  # periodic save

        cur += timedelta(days=1)
        time.sleep(0.05)

    OUT_JSON.write_text(json.dumps(result))
    for sym in SYMBOLS:
        print(f'{sym}: {len(result[sym])} trading days total')


if __name__ == '__main__':
    main()
