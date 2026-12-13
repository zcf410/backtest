"""
Range Fade S&B (buy-only leg) backtest.

Reuses the exact breakout events already established by the production
Range-Fade Spread backtest (trades_fade_sized.csv: day, symbol, broken_side,
entry_time, spot, contracts) -- same opening range (09:30-11:00 ET) and same
breakout detection/entry timing -- but instead of SELLING a credit spread at
the untouched edge, this variant just BUYS a single ATM option in the
breakout direction at entry_time (no retrace wait), and holds to a flat
15:45 ET exit. OWL last-trade pricing on both legs (no NBBO), same
convention as the original backtest.

Strike selection: round spot to the nearest listed increment (SPX $5, QQQ
$0.5), then probe outward (+/-1, +/-2 steps) if that strike has no OWL
prints that day -- same "probe for the nearest real print" approach used
for the Mag7 standalone backtest (no live option-chain access here either).

Resumable: skips any (symbol, day) already present in OUT_CSV.
Run: python3 backtest_fade_sb.py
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
OUT_CSV = Path('trades_fade_sb.csv')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN_FILE = config.OWL_TOKEN_FILE   # shared by all 4 bots and their tests -- see config.py at repo root
BASE = 'https://owl-336052484516.us-central1.run.app'
OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
STRIKE_INCR = {'SPX': 5.0, 'QQQ': 0.5}
EXIT_TIME = '15:45'
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_fade_sb.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('fadesb')


def owl_get_bars(occ_or_symbol, day, retries=5):
    token = TOKEN_FILE.read_text().strip()
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    params = {'symbol': occ_or_symbol, 'period': '1m', 'from': day, 'to': tomorrow, 'limit': 5000}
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


def price_at_or_after(minute_map, hhmm):
    times = sorted(minute_map.keys())
    for t in times:
        if t >= hhmm:
            return minute_map[t], t
    return None, None


def price_at_or_before(minute_map, hhmm):
    times = sorted(minute_map.keys())
    for t in reversed(times):
        if t <= hhmm:
            return minute_map[t], t
    return None, None


def find_atm_contract(symbol, day, right, spot):
    """Round spot to the nearest listed increment, then probe +/-1, +/-2
    steps outward until a strike with real OWL prints that day is found."""
    incr = STRIKE_INCR[symbol]
    base = round(spot / incr) * incr
    for offset in [0, -1, 1, -2, 2, -3, 3]:
        strike = base + offset * incr
        occ = occ_symbol(symbol, day, right, strike)
        bars = owl_get_bars(occ, day)
        if bars:
            return strike, occ, bars
        time.sleep(0.2)
    return None, None, []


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
    log.info(f'{len(events)} breakout events total, {len(done)} already done, resuming.')

    n_processed = 0
    for ev in events:
        symbol, day = ev['symbol'], ev['day']
        if (symbol, day) in done:
            continue

        right = 'C' if ev['broken_side'] == 'high' else 'P'
        spot = float(ev['spot'])
        entry_time = ev['entry_time']
        contracts = int(ev['contracts'])

        strike, occ, bars = find_atm_contract(symbol, day, right, spot)
        if strike is None:
            log.warning(f'{symbol} {day}: no ATM contract with OWL prints found near spot={spot}.')
            append_row({'day': day, 'symbol': symbol, 'broken_side': ev['broken_side'], 'right': right,
                        'strike': None, 'spot': spot, 'entry_time': entry_time, 'entry_price': None,
                        'exit_time': None, 'exit_price': None, 'contracts': contracts, 'pnl_dollar': None,
                        'error': 'no contract found'}, write_header)
            write_header = False
            continue

        minute_map = bars_by_minute(bars)
        entry_price, actual_entry_t = price_at_or_after(minute_map, entry_time)
        exit_price, actual_exit_t = price_at_or_before(minute_map, EXIT_TIME)

        if entry_price is None or exit_price is None:
            log.warning(f'{symbol} {day}: missing entry/exit price (entry={entry_price}, exit={exit_price}).')
            append_row({'day': day, 'symbol': symbol, 'broken_side': ev['broken_side'], 'right': right,
                        'strike': strike, 'spot': spot, 'entry_time': entry_time, 'entry_price': entry_price,
                        'exit_time': actual_exit_t, 'exit_price': exit_price, 'contracts': contracts,
                        'pnl_dollar': None, 'error': 'missing price'}, write_header)
            write_header = False
            continue

        pnl_dollar = (exit_price - entry_price) * 100 * contracts
        append_row({'day': day, 'symbol': symbol, 'broken_side': ev['broken_side'], 'right': right,
                    'strike': strike, 'spot': spot, 'entry_time': actual_entry_t, 'entry_price': entry_price,
                    'exit_time': actual_exit_t, 'exit_price': exit_price, 'contracts': contracts,
                    'pnl_dollar': pnl_dollar, 'error': None}, write_header)
        write_header = False

        n_processed += 1
        log.info(f'[{n_processed}/{len(events)}] {symbol} {day} buy {right}{strike} @ {actual_entry_t}='
                  f'{entry_price:.2f} -> {actual_exit_t}={exit_price:.2f} x{contracts} pnl=${pnl_dollar:+.0f}')
        time.sleep(0.15)

    log.info('DONE. All events processed.')


if __name__ == '__main__':
    main()
