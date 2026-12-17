"""
Fetch OWL's real signed net GEX (dealer gamma exposure, $B per 1% move,
call positive / put negative) at ~10:03 ET for each of the 279 current-rule
SPX candidates (day/right/strike/entry_ask from owl_variant_close05_results.csv),
via /api/v1/user/options/gex_walls (tf=3min grid, so a row at t='10:03'
lines up exactly with this strategy's SIGNAL_BAR_CLOSE). All of OWL's history
came back already server-side cached when spot-checked (~1-1.5s/call, no
need for the old rate-limited "build" path some other session's scripts
were written around).

Resumable (skips days already in OUT_CSV). Run: python3 owl_fetch_gex_at_entry.py
"""
import csv
import json
import time
import urllib.request
import urllib.error
import logging
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN = config.OWL_TOKEN_FILE.read_text().strip()
BASE = 'https://owl-336052484516.us-central1.run.app'
CANDIDATES_CSV = '/tmp/scaled_target_candidates.csv'
OUT_CSV = Path('owl_gex_at_entry_results.csv')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_fetch_gex_at_entry.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlgex')


def owl_get(path, retries=6):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(f'{BASE}{path}', headers={'Authorization': f'Bearer {TOKEN}'})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                time.sleep(10 * (attempt + 1))
            else:
                raise
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'owl_get failed: {last}')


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


def main():
    cands = pd.read_csv(CANDIDATES_CSV)
    days = sorted(cands['day'].unique())
    done = already_done()
    write_header = not OUT_CSV.exists()
    log.info(f'{len(days)} unique days total, {len(done)} already done, resuming.')

    n_processed = 0
    for day in days:
        if day in done:
            continue
        try:
            data = owl_get(f'/api/v1/user/options/gex_walls?underlying=SPX&t=10:00&day={day}')
        except Exception as e:
            log.error(f'{day}: gex_walls fetch failed: {e}')
            append_row({'day': day, 'net_gex_1003': None, 'spot_1003': None, 'error': str(e)}, write_header)
            write_header = False
            continue

        rows = data.get('rows', [])
        row_1003 = next((r for r in rows if r.get('t') == '10:03'), None)
        if row_1003 is None:
            # fall back to nearest available row to 10:03 if the exact tick is missing
            row_1003 = min(rows, key=lambda r: abs(_hhmm_to_min(r['t']) - _hhmm_to_min('10:03'))) if rows else None

        if row_1003 is None:
            append_row({'day': day, 'net_gex_1003': None, 'spot_1003': None, 'error': 'no rows'}, write_header)
            write_header = False
            continue

        append_row({'day': day, 'net_gex_1003': row_1003.get('net'), 'spot_1003': row_1003.get('spot'),
                     'row_time': row_1003.get('t'), 'error': None}, write_header)
        write_header = False
        n_processed += 1
        log.info(f'[{n_processed}/{len(days)}] {day}: net_gex@{row_1003.get("t")}={row_1003.get("net")}')
        time.sleep(0.3)

    log.info('DONE.')


def _hhmm_to_min(s):
    h, m = s.split(':')
    return int(h) * 60 + int(m)


if __name__ == '__main__':
    main()
