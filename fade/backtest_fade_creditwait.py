"""
Range-Fade Spread, credit-wait entry variant.

Same breakout events, same anchor/width spread (short_strike/long_strike/
sold_type already fixed per event by the production backtest in
trades_fade_sized.csv) -- but instead of entering immediately at
breakout+1min, this variant WAITS and only enters the first minute (from
the original entry_time up to a 15:30 ET cutoff) where the spread's net
credit (short last-trade price - long last-trade price, same OWL
convention as the original) is >= a threshold. If the threshold is never
reached by the cutoff, that day is skipped (no trade) -- same "give up"
philosophy as the rest of this project's variants.

Sweeps THRESHOLDS in one pass per event (one pair of OWL day-bar fetches
for the short/long legs, reused across all thresholds) to avoid re-fetching.
Exit, once entered: buy back at <=$0.005 (zeroed out), else flatten at the
last bar at/before 15:45 ET -- identical exit rule to the original.

New files only -- does not touch trades_fade_sized.csv or report.html.
Resumable: skips any (symbol, day) whose short/long bars were already
cached to disk.
Run: python3 backtest_fade_creditwait.py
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
OUT_CSV = Path('trades_fade_creditwait.csv')
CACHE_DIR = Path('/tmp/fade_creditwait_cache')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN_FILE = config.OWL_TOKEN_FILE   # shared by all 4 bots and their tests -- see config.py at repo root
BASE = 'https://owl-336052484516.us-central1.run.app'
OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
# Multiples of each event's own ORIGINAL (breakout+1min) net credit -- a flat
# dollar threshold doesn't work across two symbols whose credits live on very
# different scales (SPX net_credit observed up to ~$5, QQQ up to ~$1, both
# with medians well under $0.50); a per-event multiplier of the baseline
# credit already available at breakout scales naturally with each event.
THRESHOLDS = [1.0, 2.0, 3.0, 4.0, 5.0]
SEARCH_CUTOFF = '15:30'
EXIT_TIME = '15:45'
ZEROED_AT = 0.005
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_fade_creditwait.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('creditwait')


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
                data = json.loads(resp.read())
            return data.get('bars', [])
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'owl_get_bars failed: {last}')


def occ_symbol(symbol, day, right, strike):
    root = OCC_ROOT[symbol]
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:{root}{yymmdd}{right}{int(round(strike * 1000)):08d}'


def bars_by_minute(bars):
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        out[d.strftime('%H:%M')] = b['c']
    return out


def cached_bars(symbol, day, right, strike):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = f'{symbol}_{day}_{right}_{strike}'.replace('.', 'p')
    f = CACHE_DIR / f'{key}.json'
    if f.exists():
        return json.loads(f.read_text())
    occ = occ_symbol(symbol, day, right, strike)
    bars = owl_get_bars(occ, day)
    f.write_text(json.dumps(bars))
    return bars


def already_done():
    if not OUT_CSV.exists():
        return set()
    with open(OUT_CSV) as f:
        return set((r['symbol'], r['day'], r['mult']) for r in csv.DictReader(f))


def append_rows(rows, write_header):
    if not rows:
        return write_header
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        if write_header:
            w.writeheader()
        for r in rows:
            w.writerow(r)
    return False


def simulate(short_map, long_map, entry_time, threshold_mult, baseline_credit, contracts):
    required = threshold_mult * baseline_credit
    times = sorted(set(short_map) & set(long_map))
    times = [t for t in times if entry_time <= t <= SEARCH_CUTOFF]
    entry_t, entry_credit = None, None
    for t in times:
        credit = short_map[t] - long_map[t]
        if credit >= required:
            entry_t, entry_credit = t, credit
            break
    if entry_t is None:
        return None

    exit_times = sorted(t for t in (set(short_map) & set(long_map)) if entry_t <= t <= EXIT_TIME)
    exit_t, exit_val, exit_reason = None, None, None
    for t in exit_times:
        cost = short_map[t] - long_map[t]
        if cost <= ZEROED_AT:
            exit_t, exit_val, exit_reason = t, max(cost, 0.0), 'zeroed_out'
            break
    if exit_t is None:
        if not exit_times:
            return None
        exit_t = exit_times[-1]
        exit_val = max(short_map[exit_t] - long_map[exit_t], 0.0)
        exit_reason = 'eod_flatten'

    pnl_dollar = (entry_credit - exit_val) * 100 * contracts
    return {
        'entry_time': entry_t, 'entry_credit': entry_credit,
        'exit_time': exit_t, 'exit_val': exit_val, 'exit_reason': exit_reason,
        'pnl_dollar': pnl_dollar,
    }


def main():
    with open(IN_CSV) as f:
        events = list(csv.DictReader(f))
    done = already_done()
    write_header = not OUT_CSV.exists()
    log.info(f'{len(events)} breakout events, {len(THRESHOLDS)} thresholds each, '
             f'{len(done)} (symbol,day,threshold) combos already done.')

    n_processed = 0
    for ev in events:
        symbol, day = ev['symbol'], ev['day']
        if all((symbol, day, str(th)) in done for th in THRESHOLDS):
            continue

        right = ev['sold_type']
        short_strike = float(ev['short_strike'])
        long_strike = float(ev['long_strike'])
        contracts = int(ev['contracts'])
        orig_entry_time = ev['entry_time']
        baseline_credit = float(ev['net_credit'])

        try:
            short_bars = cached_bars(symbol, day, right, short_strike)
            long_bars = cached_bars(symbol, day, right, long_strike)
        except Exception as e:
            log.error(f'{symbol} {day}: bars fetch failed: {e}')
            continue

        short_map = bars_by_minute(short_bars)
        long_map = bars_by_minute(long_bars)

        rows = []
        for th in THRESHOLDS:
            if (symbol, day, str(th)) in done:
                continue
            result = simulate(short_map, long_map, orig_entry_time, th, baseline_credit, contracts)
            if result is None:
                rows.append({'day': day, 'symbol': symbol, 'mult': th, 'baseline_credit': baseline_credit,
                             'broken_side': ev['broken_side'], 'sold_type': right, 'short_strike': short_strike,
                             'long_strike': long_strike, 'contracts': contracts, 'triggered': False,
                             'entry_time': None, 'entry_credit': None, 'exit_time': None, 'exit_val': None,
                             'exit_reason': None, 'pnl_dollar': None})
            else:
                rows.append({'day': day, 'symbol': symbol, 'mult': th, 'baseline_credit': baseline_credit,
                             'broken_side': ev['broken_side'], 'sold_type': right, 'short_strike': short_strike,
                             'long_strike': long_strike, 'contracts': contracts, 'triggered': True, **result})

        write_header = append_rows(rows, write_header)
        n_processed += 1
        n_trig = sum(1 for r in rows if r['triggered'])
        log.info(f'[{n_processed}] {symbol} {day}: {n_trig}/{len(THRESHOLDS)} thresholds triggered')
        time.sleep(0.1)

    log.info('DONE. All events processed.')


if __name__ == '__main__':
    main()
