"""
Phase 2 of the 0.3x-ATR-threshold entry variant: for the ~70 days that newly
qualify under a 0.3x threshold but NOT under the current live 0.5x threshold
(see owl_variant_thresh03_signals.csv, built by phase1 from the local SQLite
underlying cache), fetch real OWL NBBO for entry/exit -- same mechanics as
owl_variant_close05.py / backtest_mom10_november.py: ATM strike probed
outward in $5 steps from the 10:03 bar's close, entry ask via quote_at at
10:04:10 ET, $10 SPX_MIN_COST floor, exit via quotes_at poll (target=1.20x,
EOD flatten 15:30).

Output matches owl_variant_close05_results.csv's columns so the two can be
concatenated directly for the full 0.3x-vs-current comparison.

Resumable: skips any day already in OUT_CSV.
Run: python3 owl_variant_thresh03_phase2_nbbo.py
"""
import csv
import json
import logging
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

TOKEN_FILE = config.OWL_TOKEN_FILE
BASE = 'https://owl-336052484516.us-central1.run.app'
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

SQLITE_PATH = Path.home() / 'Downloads' / 'qqq_spx_0dte_1m.sqlite'
SIGNALS_CSV = Path(__file__).parent / 'owl_variant_thresh03_signals.csv'
CLOSE05_CSV = Path(__file__).parent / 'owl_variant_close05_results.csv'
OUT_CSV = Path(__file__).parent / 'owl_variant_thresh03_new_results.csv'

SPX_MIN_COST = 10.0
TARGET_MULT = 1.20
EOD_FLATTEN_TIME_STR = '15:30'
ENTRY_QUOTE_TIME = '10:04:10'
STRIKE_STEP = 5.0
FIELDNAMES = ['symbol', 'day', 'right', 'strike', 'occ', 'entry_ask', 'exit_price', 'exit_time', 'hit_target', 'pnl_dollar', 'error']

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s',
                     handlers=[logging.FileHandler(Path(__file__).parent / 'owl_variant_thresh03_phase2.log'),
                               logging.StreamHandler(sys.stdout)])
log = logging.getLogger('phase2')


def owl_get(path, retries=5):
    token = TOKEN_FILE.read_text().strip()
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(f'{BASE}{path}', headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                time.sleep(3 * (attempt + 1))
            else:
                raise
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'owl_get failed for {path}: {last}')


def owl_post(path, payload, retries=6):
    token = TOKEN_FILE.read_text().strip()
    data = json.dumps(payload).encode()
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(f'{BASE}{path}', data=data, method='POST',
                                          headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                time.sleep(4 * (attempt + 1))
            else:
                raise
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'owl_post failed for {path}: {last}')


def occ_symbol(day, right, strike):
    yymmdd = day.replace('-', '')[2:]
    return f'O:SPXW{yymmdd}{right}{int(round(strike * 1000)):08d}'


def probe_strike_for_quote(day, right, target):
    target_rounded = round(target / STRIKE_STEP) * STRIKE_STEP
    for offset_steps in range(0, 21):
        for sign in ((1, -1) if offset_steps else (1,)):
            strike = target_rounded + sign * offset_steps * STRIKE_STEP
            occ = occ_symbol(day, right, strike)
            try:
                q = owl_get(f'/api/v1/user/options/quote_at?contract={occ}&at={urllib.parse.quote(day + " " + ENTRY_QUOTE_TIME)}')
            except Exception:
                continue
            if q.get('ask') and q.get('bid'):
                return strike, occ, q
    return None, None, None


def poll_exit(occ, day, entry_ask):
    target = entry_ask * TARGET_MULT
    times = []
    t = datetime.strptime(f'{day} 10:05:10', '%Y-%m-%d %H:%M:%S')
    end = datetime.strptime(f'{day} {EOD_FLATTEN_TIME_STR}:40', '%Y-%m-%d %H:%M:%S')
    while t <= end:
        times.append(t.strftime('%Y-%m-%d %H:%M:%S'))
        t += timedelta(seconds=30)

    all_quotes = []
    for i in range(0, len(times), 480):
        chunk = times[i:i + 480]
        items = [{'contract': occ, 'at': ts} for ts in chunk]
        batch = owl_post('/api/v1/user/options/quotes_at', {'items': items})
        all_quotes.extend(batch.get('results', []))
        time.sleep(0.3)

    for ts, q in zip(times, all_quotes):
        bid = q.get('bid')
        if bid and bid >= target:
            return bid, ts, True
    last_bid = None
    last_ts = times[-1] if times else None
    for ts, q in zip(times, all_quotes):
        if q.get('bid'):
            last_bid, last_ts = q['bid'], ts
    return last_bid, last_ts, False


def ref_spot_for_day(con, day):
    cur = con.cursor()
    cur.execute("SELECT ts, c FROM und_1m WHERE sym='SPX' AND day=? ORDER BY ts", (day,))
    rows = cur.fetchall()
    for ts, c in rows:
        d = datetime.fromtimestamp(ts / 1000, tz=UTC).astimezone(NY)
        if d.strftime('%H:%M') == '10:03':
            return c
    return None


def already_done():
    if not OUT_CSV.exists():
        return set()
    with open(OUT_CSV) as f:
        return {row['day'] for row in csv.DictReader(f)}


def append_row(row):
    is_new = not OUT_CSV.exists()
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES)
        if is_new:
            w.writeheader()
        w.writerow(row)


def main():
    sig = list(csv.DictReader(open(SIGNALS_CSV)))
    close05_days = set(r['day'] for r in csv.DictReader(open(CLOSE05_CSV)) if r['symbol'] == 'SPX')
    new03 = [r for r in sig if r['status'] == 'ok' and r['day'] not in close05_days
             and 0.3 <= float(r['abs_disp_over_atr']) < 0.5]
    log.info(f'{len(new03)} new candidate days under 0.3x threshold (not already in 0.5x cache).')

    con = sqlite3.connect(SQLITE_PATH)
    done = already_done()
    todo = [r for r in new03 if r['day'] not in done]
    log.info(f'{len(done)} already done, {len(todo)} to go.')

    for r in todo:
        day, right = r['day'], r['right']
        try:
            ref_spot = ref_spot_for_day(con, day)
            if ref_spot is None:
                row = {'symbol': 'SPX', 'day': day, 'right': right, 'strike': '', 'occ': '',
                       'entry_ask': '', 'exit_price': '', 'exit_time': '', 'hit_target': '',
                       'pnl_dollar': '', 'error': 'no_ref_spot'}
                append_row(row)
                log.info(f'{day} no_ref_spot')
                continue

            strike, occ, entry_q = probe_strike_for_quote(day, right, ref_spot)
            if strike is None:
                row = {'symbol': 'SPX', 'day': day, 'right': right, 'strike': '', 'occ': '',
                       'entry_ask': '', 'exit_price': '', 'exit_time': '', 'hit_target': '',
                       'pnl_dollar': '', 'error': 'no_entry_quote'}
                append_row(row)
                log.info(f'{day} no_entry_quote')
                continue

            entry_ask = entry_q['ask']
            if entry_ask < SPX_MIN_COST:
                row = {'symbol': 'SPX', 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                       'entry_ask': entry_ask, 'exit_price': '', 'exit_time': '', 'hit_target': '',
                       'pnl_dollar': '', 'error': 'below_cost_floor'}
                append_row(row)
                log.info(f'{day} below_cost_floor entry_ask={entry_ask}')
                continue

            exit_bid, exit_ts, hit_target = poll_exit(occ, day, entry_ask)
            if exit_bid is None:
                row = {'symbol': 'SPX', 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                       'entry_ask': entry_ask, 'exit_price': '', 'exit_time': '', 'hit_target': '',
                       'pnl_dollar': '', 'error': 'no_exit_quote'}
                append_row(row)
                log.info(f'{day} no_exit_quote')
                continue

            pnl_dollar = round((exit_bid - entry_ask) * 100, 2)
            row = {'symbol': 'SPX', 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                   'entry_ask': entry_ask, 'exit_price': exit_bid, 'exit_time': exit_ts,
                   'hit_target': hit_target, 'pnl_dollar': pnl_dollar, 'error': ''}
            append_row(row)
            log.info(f'{day} {right} {strike}@{entry_ask}: exit={exit_bid}@{exit_ts} hit={hit_target} pnl=${pnl_dollar:+.2f}')
        except Exception as e:
            row = {'symbol': 'SPX', 'day': day, 'right': right, 'strike': '', 'occ': '',
                   'entry_ask': '', 'exit_price': '', 'exit_time': '', 'hit_target': '',
                   'pnl_dollar': '', 'error': f'{type(e).__name__}:{e}'}
            append_row(row)
            log.info(f'{day} ERROR {e}')

    con.close()
    log.info('DONE.')


if __name__ == '__main__':
    main()
