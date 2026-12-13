"""
Exit variant: add a $2000 hard stop-loss to the current live rule. For each of
the 279 current-config candidates (ATM, $10 floor -- reused from
owl_variant_close05_results.csv for day/right/strike/entry_ask), re-scan the
full intraday bid path (quotes_at, every 30s from 10:05:10 to 15:30:40) and
compute BOTH exit outcomes from the SAME path in one pass:
  - baseline: +20% target / 15:30 flatten (no stop) -- should closely match
    the cached owl_variant_close05_results.csv numbers; serves as a
    consistency check on this fresh data pull.
  - stoploss: +20% target OR bid <= entry_ask - 20 (a $2000 MTM loss on 1
    contract) OR 15:30 flatten -- whichever comes first in time.
A stop can get hit and the price can still recover to +20% later in the SAME
day (0DTE whipsaw) -- that's exactly the scenario this variant needs the real
path for, not just the final outcome.

Resumable (skips days already in OUT_CSV). Run: python3 owl_variant_stoploss2000.py
"""
import csv
import json
import time
import urllib.request
import urllib.error
import logging
import sys
from pathlib import Path
from datetime import datetime, timedelta

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN = config.OWL_TOKEN_FILE.read_text().strip()   # shared by all 4 bots and their tests -- see config.py at repo root
BASE = 'https://owl-336052484516.us-central1.run.app'
CANDIDATES_CSV = '/tmp/stoploss2000_candidates.csv'
OUT_CSV = Path('owl_variant_stoploss2000_results.csv')
TARGET_MULT = 1.20
STOP_DOLLAR = 2000.0   # per 1 contract -> stop at entry_ask - STOP_DOLLAR/100

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_stoploss2000.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlstop')


def owl_post(path, payload, retries=6):
    data = json.dumps(payload).encode()
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(f'{BASE}{path}', data=data, method='POST',
                                          headers={'Authorization': f'Bearer {TOKEN}', 'Content-Type': 'application/json'})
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
    raise RuntimeError(f'owl_post failed: {last}')


def occ_symbol(day, right, strike):
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:SPXW{yymmdd}{right}{int(round(strike * 1000)):08d}'


def chunked(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def already_done():
    if not OUT_CSV.exists():
        return set()
    return set(pd.read_csv(OUT_CSV)['day'])


def append_row(row, write_header):
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if write_header:
            w.writeheader()
        w.writerow(row)


def main():
    cands = pd.read_csv(CANDIDATES_CSV)
    done = already_done()
    write_header = not OUT_CSV.exists()
    log.info(f'{len(cands)} candidates total, {len(done)} already done, resuming.')

    n_processed = 0
    for _, row in cands.iterrows():
        day, right, strike, entry_ask = row['day'], row['right'], row['strike'], row['entry_ask']
        if day in done:
            continue

        occ = occ_symbol(day, right, strike)
        target = entry_ask * TARGET_MULT
        stop_price = entry_ask - STOP_DOLLAR / 100

        times = []
        t = datetime.strptime(f'{day} 10:05:10', '%Y-%m-%d %H:%M:%S')
        end = datetime.strptime(f'{day} 15:30:40', '%Y-%m-%d %H:%M:%S')
        while t <= end:
            times.append(t.strftime('%Y-%m-%d %H:%M:%S'))
            t += timedelta(seconds=30)

        all_quotes = []
        ok = True
        for chunk in chunked(times, 480):
            items = [{'contract': occ, 'at': ts} for ts in chunk]
            try:
                batch = owl_post('/api/v1/user/options/quotes_at', {'items': items})
            except Exception as e:
                log.error(f'{day}: batch failed: {e}')
                ok = False
                break
            all_quotes.extend(batch.get('results', []))
            time.sleep(0.4)

        if not ok:
            append_row({'day': day, 'right': right, 'strike': strike, 'entry_ask': entry_ask,
                        'base_exit': None, 'base_time': None, 'base_reason': None,
                        'stop_exit': None, 'stop_time': None, 'stop_reason': None,
                        'error': 'batch failed'}, write_header)
            write_header = False
            continue

        # baseline: +20% / 15:30 only
        base_exit, base_time, base_reason = None, None, None
        for ts, q in zip(times, all_quotes):
            bid = q.get('bid')
            if bid and bid >= target:
                base_exit, base_time, base_reason = bid, ts, 'target'
                break
        if base_exit is None:
            lastq = all_quotes[-1] if all_quotes else {}
            base_exit = lastq.get('bid') or 0.0
            base_time = times[-1] if times else None
            base_reason = 'eod'

        # stoploss: +20% OR stop OR 15:30, whichever comes first in time
        stop_exit, stop_time, stop_reason = None, None, None
        for ts, q in zip(times, all_quotes):
            bid = q.get('bid')
            if not bid:
                continue
            if bid >= target:
                stop_exit, stop_time, stop_reason = bid, ts, 'target'
                break
            if bid <= stop_price:
                stop_exit, stop_time, stop_reason = bid, ts, 'stop'
                break
        if stop_exit is None:
            lastq = all_quotes[-1] if all_quotes else {}
            stop_exit = lastq.get('bid') or 0.0
            stop_time = times[-1] if times else None
            stop_reason = 'eod'

        append_row({'day': day, 'right': right, 'strike': strike, 'entry_ask': entry_ask,
                    'base_exit': base_exit, 'base_time': base_time, 'base_reason': base_reason,
                    'stop_exit': stop_exit, 'stop_time': stop_time, 'stop_reason': stop_reason,
                    'error': None}, write_header)
        write_header = False

        n_processed += 1
        base_pnl = (base_exit - entry_ask) * 100
        stop_pnl = (stop_exit - entry_ask) * 100
        log.info(f'[{n_processed}] {day} {right} {strike}@{entry_ask:.2f}: '
                  f'base={base_exit:.2f}@{base_time}({base_reason}) pnl=${base_pnl:+.0f}  |  '
                  f'stop={stop_exit:.2f}@{stop_time}({stop_reason}) pnl=${stop_pnl:+.0f}')
        time.sleep(0.5)

    log.info('DONE.')


if __name__ == '__main__':
    main()
