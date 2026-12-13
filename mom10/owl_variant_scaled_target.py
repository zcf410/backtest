"""
Exit variant: scale the take-profit target UP when the entry premium is
higher, instead of the flat +20% (TARGET_MULT=1.20) used by the current live
rule. Idea: a higher entry_ask means a bigger ATR move was required to
trigger the signal in the first place (signal = |close(10:03)-close(10:00)|
>= 0.5*ATR(14)), so a pricier contract may have more room to run before 15:30
and a flat 20% could be leaving money on the table on those days.

For each of the 279 current-config SPX candidates (ATM, $10 floor -- reused
from owl_variant_close05_results.csv for day/right/strike/entry_ask),
re-scan the full intraday bid path (quotes_at, every 30s from 10:05:10 to
15:30:40) ONCE and compute FOUR outcomes from the SAME path in one pass:
  - baseline:  flat target = entry_ask * 1.20                 (consistency
               check -- should closely match owl_variant_close05_results.csv)
  - scheme_a (mild):       <$14 -> 1.20x | $14-20 -> 1.30x | >=$20 -> 1.40x
  - scheme_b (aggressive): <$14 -> 1.20x | $14-20 -> 1.40x | >=$20 -> 1.60x
  - scheme_c (linear):     1.20x + 0.01 * max(0, entry_ask-10), capped at 1.50x
All four always flatten at 15:30 if the target is never hit (same as
baseline) -- this variant only changes WHERE the target line sits, not the
EOD fallback.

Resumable (skips days already in OUT_CSV). Run: python3 owl_variant_scaled_target.py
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
CANDIDATES_CSV = '/tmp/scaled_target_candidates.csv'
OUT_CSV = Path('owl_variant_scaled_target_results.csv')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_scaled_target.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlscaled')


def target_mult_a(entry_ask):
    if entry_ask < 14:
        return 1.20
    if entry_ask < 20:
        return 1.30
    return 1.40


def target_mult_b(entry_ask):
    if entry_ask < 14:
        return 1.20
    if entry_ask < 20:
        return 1.40
    return 1.60


def target_mult_c(entry_ask):
    return min(1.50, 1.20 + 0.01 * max(0, entry_ask - 10))


SCHEMES = {
    'base': lambda ea: 1.20,
    'scheme_a': target_mult_a,
    'scheme_b': target_mult_b,
    'scheme_c': target_mult_c,
}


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


def resolve(times, quotes, target):
    for ts, q in zip(times, quotes):
        bid = q.get('bid')
        if bid and bid >= target:
            return bid, ts, 'target'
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
            for name in SCHEMES:
                row_out[f'{name}_exit'] = None
                row_out[f'{name}_time'] = None
                row_out[f'{name}_reason'] = None
            row_out['error'] = 'batch failed'
            append_row(row_out, write_header)
            write_header = False
            continue

        for name, fn in SCHEMES.items():
            mult = fn(entry_ask)
            target = entry_ask * mult
            exit_price, exit_time, reason = resolve(times, all_quotes, target)
            row_out[f'{name}_exit'] = exit_price
            row_out[f'{name}_time'] = exit_time
            row_out[f'{name}_reason'] = reason
            row_out[f'{name}_mult'] = round(mult, 3)

        append_row(row_out, write_header)
        write_header = False

        n_processed += 1
        summ = '  '.join(f'{n}={row_out[f"{n}_exit"]:.2f}@{row_out[f"{n}_mult"]:.2f}x({row_out[f"{n}_reason"]})'
                          for n in SCHEMES)
        log.info(f'[{n_processed}] {day} {right} {strike}@{entry_ask:.2f}: {summ}')
        time.sleep(0.5)

    log.info('DONE.')


if __name__ == '__main__':
    main()
