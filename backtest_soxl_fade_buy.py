"""
SOXL opening-range breakout, buy-side, 20% profit target.

SOXL only lists WEEKLY (Friday) options, no daily 0DTE like SPX/QQQ -- so
this trades Fridays only, using the Friday-expiring, same-day contract on
expiry day itself (same structural adaptation as the Mag7 standalone
backtest). Same opening range (09:30-11:00 ET high/low) and breakout rule
as the production Range-Fade Spread (first 1-min close beyond either
edge after 11:00, only if >10 min past 11:00, else skip the day) -- but
instead of selling a spread, buy a single ATM option in the breakout
direction immediately at breakout (no retrace), and take profit at a
+20% gain on the premium paid. If 20% is never reached, flatten at
15:45 ET (priced via underlying intrinsic value, same fix validated in
backtest_fade_stoploss.py).

1 contract per trade (no live option-chain access in this standalone
script, same convention as the Mag7 backtest). New files only.

Run: python3 backtest_soxl_fade_buy.py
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

OUT_CSV = Path('trades_soxl_fade_buy.csv')
SPOT_CACHE_DIR = Path('/tmp/soxl_spot_cache')
OPT_CACHE_DIR = Path('/tmp/soxl_opt_cache')
TOKEN_FILE = Path('live/owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
STRIKE_INCR = 1.0
START = '2024-10-18'
END = '2026-11-21'  # exclusive upper bound; latest complete Friday is 2026-11-20
RANGE_END = '11:00'
EARLY_BREAKOUT_CUTOFF = '11:10'  # skip if breakout happens within 10 min of 11:00
EXIT_TIME = '15:45'
TARGET_MULT = 1.20
CONTRACTS = 1
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_soxl_fade_buy.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('soxlbuy')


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


def bars_on_day(bars, day):
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def cached_spot(day):
    SPOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    f = SPOT_CACHE_DIR / f'SOXL_{day}.json'
    if f.exists():
        bars = json.loads(f.read_text())
    else:
        bars = owl_get_bars('SOXL', day)
        f.write_text(json.dumps(bars))
    return bars_on_day(bars, day)


def cached_option(day, right, strike):
    OPT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = f'{day}_{right}_{strike}'.replace('.', 'p')
    f = OPT_CACHE_DIR / f'{key}.json'
    if f.exists():
        bars = json.loads(f.read_text())
    else:
        bars = owl_get_bars(occ_symbol(day, right, strike), day)
        f.write_text(json.dumps(bars))
    return bars_on_day(bars, day)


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


def price_at_or_after(by_minute, hhmm):
    for t in sorted(by_minute):
        if t >= hhmm:
            return by_minute[t], t
    return None, None


def closing_spot(spot_map):
    candidates = [t for t in spot_map if '15:20' <= t <= '16:10']
    if candidates:
        t = min(candidates, key=lambda tt: abs(_mins(tt) - _mins(EXIT_TIME)))
    elif spot_map:
        t = max(spot_map)
    else:
        return None
    return spot_map[t]


def all_fridays(start, end):
    cur = datetime.strptime(start, '%Y-%m-%d').date()
    endd = datetime.strptime(end, '%Y-%m-%d').date()
    # advance to the first Friday
    cur += timedelta(days=(4 - cur.weekday()) % 7)
    out = []
    while cur < endd:
        out.append(cur.isoformat())
        cur += timedelta(days=7)
    return out


def main():
    fridays = all_fridays(START, END)
    log.info(f'{len(fridays)} Fridays to test, {START}..{END}.')

    rows = []
    n_skipped_no_range = 0
    n_skipped_early = 0
    n_skipped_no_breakout = 0

    for day in fridays:
        spot_map = cached_spot(day)
        range_rows = [(t, spot_map[t]) for t in spot_map if '09:30' <= t <= RANGE_END]
        if len(range_rows) < 60:  # too few bars -- likely a holiday, no real session
            n_skipped_no_range += 1
            continue
        range_hi = max(v for _, v in range_rows)
        range_lo = min(v for _, v in range_rows)

        post_range = sorted(t for t in spot_map if t > RANGE_END)
        breakout_t, breakout_side = None, None
        for t in post_range:
            s = spot_map[t]
            if s > range_hi:
                breakout_t, breakout_side = t, 'high'
                break
            if s < range_lo:
                breakout_t, breakout_side = t, 'low'
                break

        if breakout_t is None:
            n_skipped_no_breakout += 1
            continue
        if breakout_t <= EARLY_BREAKOUT_CUTOFF:
            n_skipped_early += 1
            continue

        entry_minute_idx = sorted(spot_map).index(breakout_t) if breakout_t in spot_map else None
        later_times = sorted(t for t in spot_map if t > breakout_t)
        entry_search_t = later_times[0] if later_times else breakout_t
        entry_spot = spot_map[entry_search_t]

        right = 'C' if breakout_side == 'high' else 'P'
        strike, opt_map = find_atm_contract(day, right, entry_spot)
        if strike is None:
            rows.append({'day': day, 'breakout_side': breakout_side, 'breakout_time': breakout_t,
                         'right': right, 'strike': None, 'entry_time': None, 'entry_price': None,
                         'exit_time': None, 'exit_price': None, 'exit_reason': 'no_contract',
                         'pnl_dollar': None})
            continue

        entry_price, entry_t = price_at_or_after(opt_map, entry_search_t)
        if entry_price is None:
            rows.append({'day': day, 'breakout_side': breakout_side, 'breakout_time': breakout_t,
                         'right': right, 'strike': strike, 'entry_time': None, 'entry_price': None,
                         'exit_time': None, 'exit_price': None, 'exit_reason': 'no_entry_price',
                         'pnl_dollar': None})
            continue

        target = entry_price * TARGET_MULT
        scan_times = sorted(t for t in opt_map if entry_t <= t <= EXIT_TIME)
        exit_t, exit_price, exit_reason = None, None, None
        for t in scan_times:
            if opt_map[t] >= target:
                exit_t, exit_price, exit_reason = t, opt_map[t], 'target_hit'
                break

        if exit_t is None:
            spot_close = closing_spot(spot_map)
            if spot_close is not None:
                exit_price = max(0.0, (spot_close - strike) if right == 'C' else (strike - spot_close))
            else:
                exit_price = opt_map[scan_times[-1]] if scan_times else entry_price
            exit_t, exit_reason = EXIT_TIME, 'eod_flatten'

        pnl_dollar = (exit_price - entry_price) * 100 * CONTRACTS
        rows.append({'day': day, 'breakout_side': breakout_side, 'breakout_time': breakout_t, 'right': right,
                     'strike': strike, 'entry_time': entry_t, 'entry_price': entry_price, 'exit_time': exit_t,
                     'exit_price': exit_price, 'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar})
        log.info(f'{day}: broke {breakout_side} @ {breakout_t}, buy {right}{strike} @ {entry_t}='
                  f'{entry_price:.2f}, target={target:.2f} -> {exit_reason} @ {exit_t}={exit_price:.2f} '
                  f'pnl=${pnl_dollar:+.0f}')
        time.sleep(0.1)

    with open(OUT_CSV, 'w', newline='') as f:
        fieldnames = ['day', 'breakout_side', 'breakout_time', 'right', 'strike', 'entry_time', 'entry_price',
                      'exit_time', 'exit_price', 'exit_reason', 'pnl_dollar']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)

    log.info(f'DONE. {len(fridays)} Fridays: {len(rows)} trade attempts, '
             f'{n_skipped_no_range} skipped (no range data), {n_skipped_early} skipped (early breakout), '
             f'{n_skipped_no_breakout} skipped (no breakout / range held all day).')


if __name__ == '__main__':
    main()
