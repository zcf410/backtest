"""
False-breakout reversal (buy-side) strategy.

Same opening range and breakout detection as the production Range-Fade
Spread (reuses its 525 breakout events from trades_fade_sized.csv: day,
symbol, broken_side, range_hi, range_lo, entry_time, contracts) -- but
instead of selling a credit spread betting the breakout mostly holds, this
buys a single option betting the breakout FAILS: if price closes back
inside [range_lo, range_hi] at any point between the breakout and a 15:30
ET cutoff, buy an ATM option in the OPPOSITE direction of the original
breakout (broke high and reversed back in -> buy a put; broke low and
reversed back in -> buy a call). If price never comes back inside the
range by the cutoff, skip the day -- the breakout held, there's no
"failure" signal to trade.

Exit: hold to a flat 15:45 ET close. Priced via underlying-based intrinsic
value (0DTE, ~no extrinsic left by the close) rather than a possibly stale
option last-trade print -- same fix validated in backtest_fade_stoploss.py.

New files only. Run: python3 backtest_fade_reversal.py
"""
import csv
import json
import time
import urllib.request
import urllib.parse
import logging
import sys
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IN_CSV = Path('trades_fade_sized.csv')
OUT_CSV = Path('trades_fade_reversal.csv')
SPOT_CACHE_DIR = Path('/tmp/fade_spot_cache')
OPT_CACHE_DIR = Path('/tmp/fade_reversal_opt_cache')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN_FILE = config.OWL_TOKEN_FILE   # shared by all 4 bots and their tests -- see config.py at repo root
BASE = 'https://owl-336052484516.us-central1.run.app'
OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
STRIKE_INCR = {'SPX': 5.0, 'QQQ': 0.5}
SEARCH_CUTOFF = '15:30'
EXIT_TIME = '15:45'
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_fade_reversal.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('reversal')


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


def occ_symbol(symbol, day, right, strike):
    root = OCC_ROOT[symbol]
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:{root}{yymmdd}{right}{int(round(strike * 1000)):08d}'


def bars_on_day(bars, day):
    """Filter to the target calendar day (NY) and key by HH:MM -- a from=day
    to=day+1 fetch can spill a stray bar from the next day, which would
    otherwise silently collide with same HH:MM keys."""
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def cached_spot(symbol, day):
    SPOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    f = SPOT_CACHE_DIR / f'{symbol}_{day}.json'
    if f.exists():
        bars = json.loads(f.read_text())
    else:
        bars = owl_get_bars(symbol, day)
        f.write_text(json.dumps(bars))
    return bars_on_day(bars, day)


def cached_option(symbol, day, right, strike):
    OPT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = f'{symbol}_{day}_{right}_{strike}'.replace('.', 'p')
    f = OPT_CACHE_DIR / f'{key}.json'
    if f.exists():
        bars = json.loads(f.read_text())
    else:
        occ = occ_symbol(symbol, day, right, strike)
        bars = owl_get_bars(occ, day)
        f.write_text(json.dumps(bars))
    return bars_on_day(bars, day)


def find_atm_contract(symbol, day, right, spot):
    incr = STRIKE_INCR[symbol]
    base = round(spot / incr) * incr
    for offset in [0, -1, 1, -2, 2, -3, 3]:
        strike = base + offset * incr
        bars = cached_option(symbol, day, right, strike)
        if bars:
            return strike, bars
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


def already_done():
    if not OUT_CSV.exists():
        return set()
    with open(OUT_CSV) as f:
        return set((r['symbol'], r['day']) for r in csv.DictReader(f))


def append_row(row, write_header):
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if write_header:
            w.writeheader()
        w.writerow(row)


def main():
    with open(IN_CSV) as f:
        events = list(csv.DictReader(f))
    done = already_done()
    write_header = not OUT_CSV.exists()
    log.info(f'{len(events)} breakout events, {len(done)} already done.')

    n_processed, n_triggered = 0, 0
    for ev in events:
        symbol, day = ev['symbol'], ev['day']
        if (symbol, day) in done:
            continue

        broken_side = ev['broken_side']
        range_hi, range_lo = float(ev['range_hi']), float(ev['range_lo'])
        contracts = int(ev['contracts'])
        orig_entry_time = ev['entry_time']

        try:
            spot_map = cached_spot(symbol, day)
        except Exception as e:
            log.error(f'{symbol} {day}: spot fetch failed: {e}')
            continue

        scan_times = sorted(t for t in spot_map if orig_entry_time <= t <= SEARCH_CUTOFF)
        rev_t, rev_spot = None, None
        for t in scan_times:
            s = spot_map[t]
            if range_lo <= s <= range_hi:
                rev_t, rev_spot = t, s
                break

        row_base = {'day': day, 'symbol': symbol, 'broken_side': broken_side, 'contracts': contracts}

        if rev_t is None:
            append_row({**row_base, 'triggered': False, 'right': None, 'strike': None, 'rev_time': None,
                        'rev_spot': None, 'entry_time': None, 'entry_price': None, 'exit_price': None,
                        'pnl_dollar': None}, write_header)
            write_header = False
            n_processed += 1
            continue

        right = 'P' if broken_side == 'high' else 'C'
        strike, opt_bars = find_atm_contract(symbol, day, right, rev_spot)
        if strike is None:
            append_row({**row_base, 'triggered': True, 'right': right, 'strike': None, 'rev_time': rev_t,
                        'rev_spot': rev_spot, 'entry_time': None, 'entry_price': None, 'exit_price': None,
                        'pnl_dollar': None}, write_header)
            write_header = False
            n_processed += 1
            continue

        opt_map = bars_on_day(opt_bars, day) if isinstance(opt_bars, list) else opt_bars
        entry_price, entry_t = price_at_or_after(opt_map, rev_t)
        spot_close = closing_spot(spot_map)

        if entry_price is None or spot_close is None:
            append_row({**row_base, 'triggered': True, 'right': right, 'strike': strike, 'rev_time': rev_t,
                        'rev_spot': rev_spot, 'entry_time': entry_t, 'entry_price': entry_price,
                        'exit_price': None, 'pnl_dollar': None}, write_header)
            write_header = False
            n_processed += 1
            continue

        exit_price = max(0.0, (spot_close - strike) if right == 'C' else (strike - spot_close))
        pnl_dollar = (exit_price - entry_price) * 100 * contracts

        append_row({**row_base, 'triggered': True, 'right': right, 'strike': strike, 'rev_time': rev_t,
                    'rev_spot': rev_spot, 'entry_time': entry_t, 'entry_price': entry_price,
                    'exit_price': exit_price, 'pnl_dollar': pnl_dollar}, write_header)
        write_header = False
        n_processed += 1
        n_triggered += 1
        log.info(f'[{n_processed}/{len(events)}] {symbol} {day}: broke {broken_side}, reversed @ {rev_t} '
                  f'spot={rev_spot:.2f} -> buy {right}{strike} @ {entry_t}={entry_price:.2f} '
                  f'-> close={exit_price:.2f} pnl=${pnl_dollar:+.0f}')
        time.sleep(0.1)

    log.info(f'DONE. {n_triggered}/{n_processed} events triggered a reversal trade.')


if __name__ == '__main__':
    main()
