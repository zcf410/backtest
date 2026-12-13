"""
Full 2-year ATR momentum backtest (SPX + QQQ) using OWL's real historical
NBBO instead of local last-trade data, to fix the understatement bug found
when reconciling against the live mom10_plan tool (see conversation / report
footer: last-trade series misses fast repricing moves that real bid/ask
would catch).

Entry: ask at 10:04:10 ET (quote_at).
Exit: poll bid at :10 and :40 past every minute from 10:05 to 15:30 ET
      (quotes_at, batched <=480/call); first bid >= entry_ask*1.20 wins,
      else flatten at 15:30 using the last available bid.

Resumable: skips any (symbol, day) already present in the output CSV, so a
killed/restarted run just continues. Writes incrementally (one row appended
per completed trade) so progress is never lost.

Run: python3 owl_full_backtest.py   (safe to nohup; logs to owl_full_backtest.log)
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
CANDIDATES_CSV = '/tmp/variant_close05_candidates.csv'
OUT_CSV = Path('owl_variant_close05_results.csv')
TARGET_MULT = 1.20

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_close05.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlbt')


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


def occ_symbol(symbol, day, right, strike):
    prefix = 'SPXW' if symbol == 'SPX' else 'QQQ'
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:{prefix}{yymmdd}{right}{int(round(strike * 1000)):08d}'


def chunked(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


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
        except Exception as e:
            log.error(f'{sym} {day}: entry quote failed: {e}')
            append_row({'symbol': sym, 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                        'entry_ask': None, 'exit_price': None, 'exit_time': None, 'hit_target': None,
                        'pnl_dollar': None, 'error': f'entry: {e}'}, write_header)
            write_header = False
            continue

        entry_ask = entry_data.get('ask')
        if not entry_ask:
            log.warning(f'{sym} {day}: no entry ask ({entry_data})')
            append_row({'symbol': sym, 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                        'entry_ask': None, 'exit_price': None, 'exit_time': None, 'hit_target': None,
                        'pnl_dollar': None, 'error': 'no entry ask'}, write_header)
            write_header = False
            continue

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
                log.error(f'{sym} {day}: batch failed: {e}')
                ok = False
                break
            all_quotes.extend(batch.get('results', []))
            time.sleep(0.4)

        if not ok:
            append_row({'symbol': sym, 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                        'entry_ask': entry_ask, 'exit_price': None, 'exit_time': None, 'hit_target': None,
                        'pnl_dollar': None, 'error': 'batch failed'}, write_header)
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
        append_row({'symbol': sym, 'day': day, 'right': right, 'strike': strike, 'occ': occ,
                    'entry_ask': entry_ask, 'exit_price': exit_price, 'exit_time': exit_time,
                    'hit_target': hit_target, 'pnl_dollar': pnl_dollar, 'error': None}, write_header)
        write_header = False

        n_processed += 1
        log.info(f'[{n_processed}] {sym} {day} {right} {strike}: entry={entry_ask:.2f} '
                  f'exit={exit_price:.2f}@{exit_time} hit={hit_target} pnl=${pnl_dollar:+.0f}')
        time.sleep(0.6)

    log.info('DONE. All candidates processed.')


if __name__ == '__main__':
    main()
