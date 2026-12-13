"""
Entry variant: instead of buying ATM, walk OTM (away from spot, same direction
as the signal) until finding the strike whose entry ask is closest to 80% of
the ATM ask (i.e. ~20% cheaper) -- then exit at +30% (not +20%) or 15:30
flatten, same as the other variants. Signal/day/right/ATM-strike/ATM-ask reused
from owl_variant_close05_results.csv (already $10-floor-filtered, matching the
current live config's 279 candidates) -- only the OTM-strike search and the
re-priced entry/exit are new API calls.

Resumable (skips rows already in OUT_CSV). Run: python3 owl_variant_otm20_30pct.py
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
CANDIDATES_CSV = '/tmp/otm_variant_base_candidates.csv'
OUT_CSV = Path('owl_variant_otm20_30pct_results.csv')
OTM_TARGET_FRAC = 0.80   # look for an OTM strike priced at ~80% of the ATM ask
OTM_STEP = 5.0           # SPX strike increment
OTM_MAX_STEPS = 12       # up to $60 OTM before giving up
TARGET_MULT = 1.30       # +30% profit target (vs +20% for the ATM version)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_otm20_30pct.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlotm')


def owl_get(path, retries=5):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(f'{BASE}{path}', headers={'Authorization': f'Bearer {TOKEN}'})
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
    raise RuntimeError(f'owl_get failed: {last}')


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
    return set(df['day'])


def append_row(row, write_header):
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if write_header:
            w.writeheader()
        w.writerow(row)


def find_otm_strike(day, right, atm_strike, atm_ask):
    """Walk OTM (higher strikes for calls, lower for puts) looking for the
    strike whose 10:04:10 ask is closest to OTM_TARGET_FRAC * atm_ask.
    Returns (strike, occ, ask) of the best match found, or None."""
    direction = 1 if right == 'C' else -1
    target_price = atm_ask * OTM_TARGET_FRAC
    best = None  # (abs_diff, strike, occ, ask)
    for step in range(1, OTM_MAX_STEPS + 1):
        trial_strike = atm_strike + direction * step * OTM_STEP
        occ = occ_symbol(day, right, trial_strike)
        data = owl_get(f'/api/v1/user/options/quote_at?contract={occ}&at={day}%2010:04:10')
        ask = data.get('ask')
        if not ask or ask <= 0:
            continue
        diff = abs(ask - target_price)
        if best is None or diff < best[0]:
            best = (diff, trial_strike, occ, ask)
        if ask <= target_price:
            # Crossed below target -- this or the previous step is as close as we'll get
            # with $5 granularity; best[] already tracks the closest seen so stop here.
            break
        time.sleep(0.2)
    return best[1:] if best else None


def main():
    cands = pd.read_csv(CANDIDATES_CSV)
    done = already_done()
    write_header = not OUT_CSV.exists()
    log.info(f'{len(cands)} candidates total, {len(done)} already done, resuming.')

    n_processed = 0
    for _, row in cands.iterrows():
        day, right, atm_strike, atm_ask = row['day'], row['right'], row['strike'], row['entry_ask']
        if day in done:
            continue

        found = find_otm_strike(day, right, atm_strike, atm_ask)
        if found is None:
            log.warning(f'{day}: no usable OTM strike found near {OTM_TARGET_FRAC*100:.0f}% of ATM ask {atm_ask:.2f}')
            append_row({'day': day, 'right': right, 'atm_strike': atm_strike, 'atm_ask': atm_ask,
                        'otm_strike': None, 'entry_ask': None, 'exit_price': None, 'hit_target': None,
                        'pnl_dollar': None, 'error': 'no OTM strike found'}, write_header)
            write_header = False
            continue

        otm_strike, occ, entry_ask = found
        target = entry_ask * TARGET_MULT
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
            append_row({'day': day, 'right': right, 'atm_strike': atm_strike, 'atm_ask': atm_ask,
                        'otm_strike': otm_strike, 'entry_ask': entry_ask, 'exit_price': None,
                        'hit_target': None, 'pnl_dollar': None, 'error': 'batch failed'}, write_header)
            write_header = False
            continue

        exit_price, exit_time, hit_target = None, None, False
        for ts, q in zip(times, all_quotes):
            bid = q.get('bid')
            if bid and bid >= target:
                exit_price, exit_time, hit_target = bid, ts, True
                break
        if exit_price is None:
            last_q = all_quotes[-1] if all_quotes else {}
            exit_price = last_q.get('bid') or 0.0
            exit_time = times[-1] if times else None

        pnl_dollar = (exit_price - entry_ask) * 100
        append_row({'day': day, 'right': right, 'atm_strike': atm_strike, 'atm_ask': atm_ask,
                    'otm_strike': otm_strike, 'entry_ask': entry_ask, 'exit_price': exit_price,
                    'hit_target': hit_target, 'pnl_dollar': pnl_dollar, 'error': None}, write_header)
        write_header = False

        n_processed += 1
        log.info(f'[{n_processed}] {day} {right} ATM={atm_strike}@{atm_ask:.2f} -> OTM={otm_strike}@{entry_ask:.2f} '
                  f'exit={exit_price:.2f}@{exit_time} hit={hit_target} pnl=${pnl_dollar:+.0f}')
        time.sleep(0.5)

    log.info('DONE. All candidates processed.')


if __name__ == '__main__':
    main()
