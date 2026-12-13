"""
Time-stop sweep: instead of (or beside) the $2000 MTM stop already tested,
this adds a CLOCK-TIME stop -- if the +20% target hasn't been hit by a given
cutoff time T, flatten right then at the prevailing bid instead of holding
to the normal 15:30 EOD flatten. Swept across T in
11:00,11:30,12:00,12:30,13:00,13:30,14:00,14:30,15:00 (15:30 == current
baseline, no time-stop at all, included for a same-path consistency check).

Rule per T: scan the real 30s-interval bid path chronologically from
10:05:10 --
  - first bid >= entry_ask*1.20 before T -> exit there (target).
  - else, first bid at/after T -> exit there (time-stop flatten).
  - else (target never hit AND T never reached, i.e. T > 15:30, doesn't
    happen here) -> normal 15:30 EOD flatten.

Fetches the full intraday path ONCE per trade (same 279 current-rule SPX
candidates as owl_variant_stoploss2000.py, entry_ask>=10 from
owl_variant_close05_results.csv) and evaluates every T locally from that one
path -- no need to re-fetch per threshold.

Resumable: skips any (day) already in OUT_CSV.
Run: python3 owl_variant_timestop_sweep.py
"""
import csv
import json
import logging
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

TOKEN_FILE = config.OWL_TOKEN_FILE
BASE = 'https://owl-336052484516.us-central1.run.app'

CLOSE05_CSV = Path(__file__).parent / 'owl_variant_close05_results.csv'
OUT_CSV = Path(__file__).parent / 'owl_variant_timestop_sweep_results.csv'

TARGET_MULT = 1.20
EOD_FLATTEN_TIME_STR = '15:30'
STOP_TIMES = ['11:00', '11:30', '12:00', '12:30', '13:00', '13:30', '14:00', '14:30', '15:00', '15:30']

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s',
                     handlers=[logging.FileHandler(Path(__file__).parent / 'owl_variant_timestop_sweep.log'),
                               logging.StreamHandler(sys.stdout)])
log = logging.getLogger('timestop')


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


def fetch_path(occ, day):
    """Full 30s-interval bid path from 10:05:10 to 15:30:40, same convention
    as every other variant script this session."""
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
    return list(zip(times, all_quotes))


def evaluate(path, entry_ask, stop_hhmm):
    """path: list of (timestamp_str, quote_dict) in chronological order."""
    target = entry_ask * TARGET_MULT
    last_bid, last_ts = None, None
    for ts, q in path:
        bid = q.get('bid')
        hhmm = ts[11:16]
        if bid:
            last_bid, last_ts = bid, ts
            if bid >= target:
                return bid, ts, 'target'
        if hhmm >= stop_hhmm:
            # time-stop reached without hitting target yet -- flatten at the
            # most recent known bid (this quote if it has one, else the last
            # seen bid before this point).
            if bid:
                return bid, ts, 'timestop'
            return last_bid, last_ts, 'timestop'
    return last_bid, last_ts, 'eod'


def already_done():
    if not OUT_CSV.exists():
        return set()
    with open(OUT_CSV) as f:
        return {row['day'] for row in csv.DictReader(f)}


def append_row(row, fieldnames):
    is_new = not OUT_CSV.exists()
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        if is_new:
            w.writeheader()
        w.writerow(row)


def main():
    base = [r for r in csv.DictReader(open(CLOSE05_CSV))
            if r['symbol'] == 'SPX' and r['error'] == '' and float(r['entry_ask']) >= 10]
    log.info(f'{len(base)} current-rule candidates to re-scan full path for.')

    done = already_done()
    todo = [r for r in base if r['day'] not in done]
    log.info(f'{len(done)} already done, {len(todo)} to go.')

    fieldnames = ['day', 'right', 'strike', 'entry_ask']
    for T in STOP_TIMES:
        fieldnames += [f'exit_{T}', f'time_{T}', f'reason_{T}', f'pnl_{T}']

    for r in todo:
        day, right, strike, entry_ask = r['day'], r['right'], float(r['strike']), float(r['entry_ask'])
        occ = occ_symbol(day, right, strike)
        try:
            path = fetch_path(occ, day)
            row = {'day': day, 'right': right, 'strike': strike, 'entry_ask': entry_ask}
            for T in STOP_TIMES:
                exit_px, exit_ts, reason = evaluate(path, entry_ask, T)
                pnl = round((exit_px - entry_ask) * 100, 2) if exit_px is not None else ''
                row[f'exit_{T}'] = exit_px
                row[f'time_{T}'] = exit_ts
                row[f'reason_{T}'] = reason
                row[f'pnl_{T}'] = pnl
            append_row(row, fieldnames)
            log.info(f"{day} {right} {strike}@{entry_ask} -> " +
                     ' | '.join(f"{T}:{row[f'reason_{T}']}:{row[f'pnl_{T}']}" for T in STOP_TIMES))
        except Exception as e:
            log.info(f'{day} ERROR {type(e).__name__}: {e}')

    log.info('DONE.')


if __name__ == '__main__':
    main()
