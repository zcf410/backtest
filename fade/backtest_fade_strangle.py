"""
Opening strangle (buy-side) strategy.

At 11:00 ET, once the opening range (09:30-11:00 high/low) is set, buy
BOTH an OTM call (nearest listed strike at or above range_hi) and an OTM
put (nearest listed strike at or below range_lo) -- a pure bet on the
SIZE of whatever move happens the rest of the day, regardless of
direction. Unlike the breakout-only strategies, this trades every single
day (reads from daily_ranges.json, built by build_daily_ranges.py, which
covers the full trading calendar -- not just days that happened to break
out).

Exit: hold both legs flat to the close. Priced via underlying-based
intrinsic value (0DTE, ~no extrinsic left by 15:45) -- same approach
validated in backtest_fade_stoploss.py.

New files only. Run: python3 backtest_fade_strangle.py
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

RANGES_JSON = Path('daily_ranges.json')
OUT_CSV = Path('trades_fade_strangle.csv')
OPT_CACHE_DIR = Path('/tmp/fade_strangle_opt_cache')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN_FILE = config.OWL_TOKEN_FILE   # shared by all 4 bots and their tests -- see config.py at repo root
BASE = 'https://owl-336052484516.us-central1.run.app'
OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
STRIKE_INCR = {'SPX': 5.0, 'QQQ': 0.5}
CONTRACTS = {'SPX': 3, 'QQQ': 6}
ENTRY_TIME = '11:00'
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_fade_strangle.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('strangle')


def owl_get_bars(occ, day, retries=5):
    token = TOKEN_FILE.read_text().strip()
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    params = {'symbol': occ, 'period': '1m', 'from': day, 'to': tomorrow, 'limit': 5000}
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
    raise RuntimeError(f'owl_get_bars failed for {occ} {day}: {last}')


def occ_symbol(symbol, day, right, strike):
    root = OCC_ROOT[symbol]
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:{root}{yymmdd}{right}{int(round(strike * 1000)):08d}'


def bars_on_day(bars, day):
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def cached_option(symbol, day, right, strike):
    OPT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = f'{symbol}_{day}_{right}_{strike}'.replace('.', 'p')
    f = OPT_CACHE_DIR / f'{key}.json'
    if f.exists():
        bars = json.loads(f.read_text())
    else:
        bars = owl_get_bars(occ_symbol(symbol, day, right, strike), day)
        f.write_text(json.dumps(bars))
    return bars_on_day(bars, day)


def find_otm_contract(symbol, day, right, target_strike, direction):
    """direction=+1 probes outward (further OTM) first if target has no
    prints, direction=-1 probes inward (toward ATM) first."""
    incr = STRIKE_INCR[symbol]
    base = round(target_strike / incr) * incr
    offsets = [0] + [o for pair in zip(range(1, 4), range(-1, -4, -1)) for o in
                      (pair if direction > 0 else pair[::-1])]
    for offset in offsets:
        strike = base + offset * incr
        by_minute = cached_option(symbol, day, right, strike)
        if by_minute:
            return strike, by_minute
    return None, None


def price_at_or_after(by_minute, hhmm):
    for t in sorted(by_minute):
        if t >= hhmm:
            return by_minute[t], t
    return None, None


def main():
    ranges = json.loads(RANGES_JSON.read_text())
    rows = []
    n_processed = 0

    for symbol in ['SPX', 'QQQ']:
        incr = STRIKE_INCR[symbol]
        days = sorted(ranges[symbol].keys())
        for day in days:
            info = ranges[symbol][day]
            range_hi, range_lo, close_1545 = info['range_hi'], info['range_lo'], info['close_1545']
            if close_1545 is None:
                continue

            call_target = (int(range_hi / incr) + 1) * incr  # first listed strike AT/ABOVE range_hi
            put_target = int(range_lo / incr) * incr          # first listed strike AT/BELOW range_lo

            call_strike, call_map = find_otm_contract(symbol, day, 'C', call_target, direction=+1)
            put_strike, put_map = find_otm_contract(symbol, day, 'P', put_target, direction=-1)
            if call_strike is None or put_strike is None:
                n_processed += 1
                continue

            call_entry, call_t = price_at_or_after(call_map, ENTRY_TIME)
            put_entry, put_t = price_at_or_after(put_map, ENTRY_TIME)
            if call_entry is None or put_entry is None:
                n_processed += 1
                continue

            call_exit = max(0.0, close_1545 - call_strike)
            put_exit = max(0.0, put_strike - close_1545)
            contracts = CONTRACTS[symbol]
            entry_cost = call_entry + put_entry
            exit_val = call_exit + put_exit
            pnl_dollar = (exit_val - entry_cost) * 100 * contracts

            rows.append({'day': day, 'symbol': symbol, 'range_hi': range_hi, 'range_lo': range_lo,
                         'call_strike': call_strike, 'put_strike': put_strike, 'call_entry': call_entry,
                         'put_entry': put_entry, 'close_1545': close_1545, 'call_exit': call_exit,
                         'put_exit': put_exit, 'contracts': contracts, 'entry_cost': entry_cost,
                         'exit_val': exit_val, 'pnl_dollar': pnl_dollar})
            n_processed += 1
            log.info(f'[{n_processed}] {symbol} {day}: call {call_strike}@{call_entry:.2f} + '
                      f'put {put_strike}@{put_entry:.2f} = ${entry_cost:.2f} debit -> close={close_1545:.2f} '
                      f'-> ${exit_val:.2f} pnl=${pnl_dollar:+.0f}')
            time.sleep(0.05)

    if rows:
        with open(OUT_CSV, 'w', newline='') as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    log.info(f'DONE. {len(rows)} trades written to {OUT_CSV} (of {n_processed} day/symbol candidates).')


if __name__ == '__main__':
    main()
