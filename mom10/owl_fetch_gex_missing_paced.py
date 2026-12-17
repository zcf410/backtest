"""
Fetch OWL's real net GEX at ~10:03 ET for the 60 SPX candidate days that
owl_fetch_gex_at_entry.py couldn't get (neither in the local archive nor
already OWL-server-cached) -- these hit OWL's real rate limit on building
a never-before-requested historical day ("20 not-yet-built days per hour").
Paces one request per PACE_SECS=200 (~18/hour, safely under the cap) instead
of retrying in a tight loop like the previous script did (which just burned
through the whole retry budget hitting 429 repeatedly without ever actually
waiting long enough for the window to reset).

Also fixes a column-alignment bug in the previous script: every row written
now has the exact same fixed set of keys regardless of success/failure, so
a failed row's error message can never land in the wrong CSV column.

Not resumable by day-skip logic beyond what's already in OUT_CSV (small,
fixed list -- just rerun if interrupted, already-successful days are skipped).
Run: python3 owl_fetch_gex_missing_paced.py (expect ~60*200s = ~3.3 hours)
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
MISSING_CSV = '/tmp/gex_missing_days.csv'
OUT_CSV = Path('owl_gex_missing_paced_results.csv')
PACE_SECS = 200
FIELDNAMES = ['day', 'net_gex_1003', 'spot_1003', 'row_time', 'error']

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_fetch_gex_missing_paced.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlgexpaced')


def owl_get_once(path):
    """Single attempt, no internal retry -- a 429 here means 'wait for the
    next paced slot', not 'hammer it again right away'."""
    req = urllib.request.Request(f'{BASE}{path}', headers={'Authorization': f'Bearer {TOKEN}'})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def already_done():
    if not OUT_CSV.exists():
        return set()
    df = pd.read_csv(OUT_CSV)
    return set(df[df['error'].isna()]['day'])


def append_row(row, write_header):
    row = {k: row.get(k) for k in FIELDNAMES}
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES)
        if write_header:
            w.writeheader()
        w.writerow(row)


def _hhmm_to_min(s):
    h, m = s.split(':')
    return int(h) * 60 + int(m)


def main():
    missing = pd.read_csv(MISSING_CSV)['day'].tolist()
    done = already_done()
    todo = [d for d in missing if d not in done]
    write_header = not OUT_CSV.exists()
    log.info(f'{len(missing)} missing days total, {len(done)} already fetched, {len(todo)} to go '
             f'-- pacing at one per {PACE_SECS}s (~{3600/PACE_SECS:.1f}/hour), '
             f'ETA ~{len(todo)*PACE_SECS/3600:.1f}h.')

    for i, day in enumerate(todo):
        try:
            data = owl_get_once(f'/api/v1/user/options/gex_walls?underlying=SPX&t=10:00&day={day}')
            rows = data.get('rows', [])
            r1003 = next((r for r in rows if r.get('t') == '10:03'), None)
            if r1003 is None and rows:
                r1003 = min(rows, key=lambda r: abs(_hhmm_to_min(r['t']) - 603))
            if r1003 is None:
                append_row({'day': day, 'error': 'no rows'}, write_header)
                log.warning(f'[{i+1}/{len(todo)}] {day}: no rows in response.')
            else:
                append_row({'day': day, 'net_gex_1003': r1003.get('net'), 'spot_1003': r1003.get('spot'),
                             'row_time': r1003.get('t'), 'error': None}, write_header)
                log.info(f'[{i+1}/{len(todo)}] {day}: net_gex@{r1003.get("t")}={r1003.get("net")} '
                         f'(cached={data.get("cached")})')
        except urllib.error.HTTPError as e:
            append_row({'day': day, 'error': f'HTTP {e.code}'}, write_header)
            log.warning(f'[{i+1}/{len(todo)}] {day}: HTTP {e.code} -- will show as not-done, rerun later to retry.')
        except Exception as e:
            append_row({'day': day, 'error': str(e)}, write_header)
            log.warning(f'[{i+1}/{len(todo)}] {day}: {e}')
        write_header = False

        if i < len(todo) - 1:
            time.sleep(PACE_SECS)

    log.info('DONE.')


if __name__ == '__main__':
    main()
