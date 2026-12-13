"""
Exit-rule variant: same close(10:00)+0.5xATR signal/entry as owl_variant_close05.py,
but exit is a flat 11:00 ET close instead of +20% target / 15:30 fallback -- no
batched scanning needed, just two NBBO point queries per trade (entry ask at
10:04:10, exit bid at 11:00:00), so this runs far faster than the target-chasing
variants.

Resumable (skips rows already in OUT_CSV), run: python3 owl_variant_11am_exit.py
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
TOKEN = config.OWL_TOKEN_FILE.read_text().strip()   # shared by all 4 bots and their tests -- see config.py at repo root
BASE = 'https://owl-336052484516.us-central1.run.app'
CANDIDATES_CSV = '/tmp/variant_close05_candidates.csv'
OUT_CSV = Path('owl_variant_11am_exit_results.csv')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_11am_exit.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owl11am')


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


def occ_symbol(symbol, day, right, strike):
    prefix = 'SPXW' if symbol == 'SPX' else 'QQQ'
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:{prefix}{yymmdd}{right}{int(round(strike * 1000)):08d}'


def already_done():
    if not OUT_CSV.exists():
        return set()
    df = pd.read_csv(OUT_CSV)
    return set(zip(df['symbol'], df['day']))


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
        sym, day, right, strike = row['symbol'], row['day'], row['right'], row['strike']
        if (sym, day) in done:
            continue

        occ = occ_symbol(sym, day, right, strike)
        try:
            entry_data = owl_get(f'/api/v1/user/options/quote_at?contract={occ}&at={day}%2010:04:10')
            exit_data = owl_get(f'/api/v1/user/options/quote_at?contract={occ}&at={day}%2011:00:00')
        except Exception as e:
            log.error(f'{sym} {day}: quote failed: {e}')
            append_row({'symbol': sym, 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                        'entry_ask': None, 'exit_bid': None, 'pnl_dollar': None, 'error': str(e)}, write_header)
            write_header = False
            continue

        entry_ask = entry_data.get('ask')
        exit_bid = exit_data.get('bid')
        if not entry_ask or not exit_bid:
            log.warning(f'{sym} {day}: missing price (entry_ask={entry_ask}, exit_bid={exit_bid})')
            append_row({'symbol': sym, 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                        'entry_ask': entry_ask, 'exit_bid': exit_bid, 'pnl_dollar': None,
                        'error': 'missing price'}, write_header)
            write_header = False
            continue

        pnl_dollar = (exit_bid - entry_ask) * 100
        append_row({'symbol': sym, 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                    'entry_ask': entry_ask, 'exit_bid': exit_bid, 'pnl_dollar': pnl_dollar, 'error': None},
                   write_header)
        write_header = False

        n_processed += 1
        log.info(f'[{n_processed}] {sym} {day} {right} {strike}: entry={entry_ask:.2f} exit@11:00={exit_bid:.2f} '
                  f'pnl=${pnl_dollar:+.0f}')
        time.sleep(0.3)

    log.info('DONE. All candidates processed.')


if __name__ == '__main__':
    main()
