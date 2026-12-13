"""
Extend the EOD flatten time sweep past the current 15:30 baseline, out to
15:58 (the original EOD_FLATTEN_TIME used before it was tightened to 15:30).
owl_variant_timestop_sweep.py already covered 11:00-15:30 and found later is
monotonically better up to 15:30 -- this checks whether that keeps improving
past it, or 15:30 is a local optimum.

Only the 43 of 279 current-rule SPX candidates that never hit the +20%
target by 15:30 (base_reason='eod' in owl_variant_close05_results.csv) can
possibly be affected by pushing the flatten time later -- the other 236
already exited earlier via target and are untouched by this regardless of T.
So this only fetches NEW data for those 43 (bid path from 15:30:10 to
15:58:40, every 30s) instead of re-fetching the full day for all 279.

Resumable: skips any day already in OUT_CSV.
Run: python3 owl_variant_eod_extension_sweep.py
"""
import csv
import json
import logging
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from datetime import datetime, timedelta

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN = config.OWL_TOKEN_FILE.read_text().strip()
BASE = 'https://owl-336052484516.us-central1.run.app'
CANDIDATES_CSV = '/tmp/eod_extension_candidates.csv'
OUT_CSV = Path('owl_variant_eod_extension_results.csv')
TARGET_MULT = 1.20
CUTOFFS = ['15:30', '15:35', '15:40', '15:45', '15:50', '15:55', '15:58']

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_eod_extension_sweep.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owleodext')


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
    log.info(f'{len(cands)} EOD candidates total, {len(done)} already done, resuming.')

    n_processed = 0
    for _, row in cands.iterrows():
        day, right, strike, entry_ask = row['day'], row['right'], row['strike'], row['entry_ask']
        if day in done:
            continue

        occ = occ_symbol(day, right, strike)
        target = entry_ask * TARGET_MULT

        times = []
        t = datetime.strptime(f'{day} 15:30:10', '%Y-%m-%d %H:%M:%S')
        end = datetime.strptime(f'{day} 15:58:40', '%Y-%m-%d %H:%M:%S')
        while t <= end:
            times.append(t.strftime('%Y-%m-%d %H:%M:%S'))
            t += timedelta(seconds=30)

        try:
            batch = owl_post('/api/v1/user/options/quotes_at', {'items': [{'contract': occ, 'at': ts} for ts in times]})
        except Exception as e:
            log.error(f'{day}: batch failed: {e}')
            row_out = {'day': day, 'right': right, 'strike': strike, 'entry_ask': entry_ask, 'error': 'batch failed'}
            for c in CUTOFFS:
                row_out[f'exit_{c}'] = None
                row_out[f'reason_{c}'] = None
            append_row(row_out, write_header)
            write_header = False
            continue

        quotes = batch.get('results', [])

        row_out = {'day': day, 'right': right, 'strike': strike, 'entry_ask': entry_ask, 'error': None}
        for cutoff in CUTOFFS:
            cutoff_dt = datetime.strptime(f'{day} {cutoff}:00', '%Y-%m-%d %H:%M:%S')
            exit_price, reason = None, None
            for ts, q in zip(times, quotes):
                ts_dt = datetime.strptime(ts, '%Y-%m-%d %H:%M:%S')
                if ts_dt > cutoff_dt:
                    break
                bid = q.get('bid')
                if bid and bid >= target:
                    exit_price, reason = bid, 'target'
                    break
            if exit_price is None:
                # flatten at the last quote at/before the cutoff
                usable = [(ts, q) for ts, q in zip(times, quotes)
                          if datetime.strptime(ts, '%Y-%m-%d %H:%M:%S') <= cutoff_dt and q.get('bid') is not None]
                exit_price = usable[-1][1]['bid'] if usable else 0.0
                reason = 'flatten'
            row_out[f'exit_{cutoff}'] = exit_price
            row_out[f'reason_{cutoff}'] = reason

        append_row(row_out, write_header)
        write_header = False

        n_processed += 1
        log.info(f'[{n_processed}] {day} {right} {strike}@{entry_ask:.2f}: ' +
                  ' | '.join(f'{c}={row_out[f"exit_{c}"]:.2f}({row_out[f"reason_{c}"]})' for c in CUTOFFS))
        time.sleep(0.4)

    log.info('DONE.')


if __name__ == '__main__':
    main()
