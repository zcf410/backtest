"""
Entry variant: $2000 cost cap. When the ATM contract's cost (ask*100) is
already <= $2000, trade it unchanged (same as the live config -- no new API
calls needed, those 218/279 days are just carried over from
owl_variant_close05_results.csv). When ATM costs MORE than $2000 (61/279
days), walk OTM (away from spot, same direction as the signal) until finding
the strike whose ask is <= $20 (i.e. 1 contract fits the $2000 cap), picking
the one closest to $20 from below to keep as much of the original directional
bet as possible. Exit stays +20%/15:30, same as the live config -- only entry
strike selection changes, and only on these 61 days.

Resumable (skips days already in OUT_CSV). Run: python3 owl_variant_cap2000.py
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
CANDIDATES_CSV = '/tmp/cap2000_over_candidates.csv'
OUT_CSV = Path('owl_variant_cap2000_over_results.csv')
CAP_PRICE = 20.0   # $2000 / 100 per contract
OTM_STEP = 5.0
OTM_MAX_STEPS = 15
TARGET_MULT = 1.20   # unchanged from the live config

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_cap2000.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlcap')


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
    return set(pd.read_csv(OUT_CSV)['day'])


def append_row(row, write_header):
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if write_header:
            w.writeheader()
        w.writerow(row)


def find_capped_strike(day, right, atm_strike):
    """Walk OTM until ask <= CAP_PRICE, return the FIRST strike that qualifies
    (closest to the cap from below, since price decreases monotonically OTM)."""
    direction = 1 if right == 'C' else -1
    for step in range(1, OTM_MAX_STEPS + 1):
        trial_strike = atm_strike + direction * step * OTM_STEP
        occ = occ_symbol(day, right, trial_strike)
        data = owl_get(f'/api/v1/user/options/quote_at?contract={occ}&at={day}%2010:04:10')
        ask = data.get('ask')
        if ask and 0 < ask <= CAP_PRICE:
            return trial_strike, occ, ask
        time.sleep(0.2)
    return None


def main():
    cands = pd.read_csv(CANDIDATES_CSV)
    done = already_done()
    write_header = not OUT_CSV.exists()
    log.info(f'{len(cands)} candidates needing adjustment, {len(done)} already done, resuming.')

    n_processed = 0
    for _, row in cands.iterrows():
        day, right, atm_strike, atm_ask = row['day'], row['right'], row['atm_strike'], row['atm_ask']
        if day in done:
            continue

        found = find_capped_strike(day, right, atm_strike)
        if found is None:
            log.warning(f'{day}: no strike found <= ${CAP_PRICE:.0f} within {OTM_MAX_STEPS} steps OTM')
            append_row({'day': day, 'right': right, 'atm_strike': atm_strike, 'atm_ask': atm_ask,
                        'capped_strike': None, 'entry_ask': None, 'exit_price': None, 'hit_target': None,
                        'pnl_dollar': None, 'error': 'no capped strike found'}, write_header)
            write_header = False
            continue

        capped_strike, occ, entry_ask = found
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
                        'capped_strike': capped_strike, 'entry_ask': entry_ask, 'exit_price': None,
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
                    'capped_strike': capped_strike, 'entry_ask': entry_ask, 'exit_price': exit_price,
                    'hit_target': hit_target, 'pnl_dollar': pnl_dollar, 'error': None}, write_header)
        write_header = False

        n_processed += 1
        log.info(f'[{n_processed}] {day} {right} ATM={atm_strike}@{atm_ask:.2f} -> CAPPED={capped_strike}@{entry_ask:.2f} '
                  f'exit={exit_price:.2f}@{exit_time} hit={hit_target} pnl=${pnl_dollar:+.0f}')
        time.sleep(0.5)

    log.info('DONE.')


if __name__ == '__main__':
    main()
