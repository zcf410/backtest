"""
"Option 3" follow-up: test a flat +30% resting target instead of +20%, with
an EXACT fill at the limit price (no overshoot) -- i.e. simulate a real
resting GTD limit-sell order at entry_ask*1.30, same spirit as the earlier
"exact target, no slippage" test but at the higher level. Reuses the same
279 current-rule SPX candidates (day/right/strike/entry_ask from
owl_variant_close05_results.csv).

For each candidate, re-scan the full intraday bid path (quotes_at, every 30s
from 10:05:10 to 15:30:40) ONCE and compute THREE outcomes from the SAME
path:
  - actual20: the ORIGINAL methodology (first sampled bid >= entry_ask*1.20,
    exit at that bid, overshoot included) -- consistency check vs
    owl_variant_close05_results.csv ($31,255 expected).
  - exact20: exact fill at entry_ask*1.20 the first time price is observed
    to have reached it (no overshoot) -- consistency check vs the earlier
    manual "exact target" computation ($14,109 expected).
  - exact30: exact fill at entry_ask*1.30 the first time price is observed
    to have reached that LEVEL (no overshoot) -- the new resting-order-at-30%
    scenario. If 1.30x is never reached, flatten at 15:30 using the last bid
    (same EOD fallback as everything else this session).

Resumable (skips days already in OUT_CSV). Run: python3 owl_variant_flat130_exact.py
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
TOKEN = config.OWL_TOKEN_FILE.read_text().strip()
BASE = 'https://owl-336052484516.us-central1.run.app'
CANDIDATES_CSV = '/tmp/scaled_target_candidates.csv'   # SPX, entry_ask>=10, n=279
OUT_CSV = Path('owl_variant_flat130_exact_results.csv')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_flat130_exact.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlflat130')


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
    df = pd.read_csv(OUT_CSV)
    return set(df[df['error'].isna()]['day'])


def append_row(row, write_header):
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if write_header:
            w.writeheader()
        w.writerow(row)


def resolve(times, quotes, target_mult, entry_ask, exact):
    target = entry_ask * target_mult
    for ts, q in zip(times, quotes):
        bid = q.get('bid')
        if bid and bid >= target:
            return (target if exact else bid), ts, 'target'
    lastq = quotes[-1] if quotes else {}
    return (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'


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

        row_out = {'day': day, 'right': right, 'strike': strike, 'entry_ask': entry_ask, 'error': None}
        if not ok:
            for name in ['actual20', 'exact20', 'exact30']:
                row_out[f'{name}_exit'] = None
                row_out[f'{name}_time'] = None
                row_out[f'{name}_reason'] = None
            row_out['error'] = 'batch failed'
            append_row(row_out, write_header)
            write_header = False
            continue

        for name, mult, exact in [('actual20', 1.20, False), ('exact20', 1.20, True), ('exact30', 1.30, True)]:
            exit_price, exit_time, reason = resolve(times, all_quotes, mult, entry_ask, exact)
            row_out[f'{name}_exit'] = exit_price
            row_out[f'{name}_time'] = exit_time
            row_out[f'{name}_reason'] = reason

        append_row(row_out, write_header)
        write_header = False

        n_processed += 1
        summ = '  '.join(f'{n}={row_out[f"{n}_exit"]:.2f}({row_out[f"{n}_reason"]})' for n in ['actual20', 'exact20', 'exact30'])
        log.info(f'[{n_processed}] {day} {right} {strike}@{entry_ask:.2f}: {summ}')
        time.sleep(0.5)

    log.info('DONE.')


if __name__ == '__main__':
    main()
