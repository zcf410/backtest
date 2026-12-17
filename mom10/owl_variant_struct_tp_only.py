"""
Exit variant: use the 30-min structure break ONLY as a take-profit trigger,
never as a stop-loss. Same ratcheting reference-bucket mechanics as
owl_variant_structure_break.py (most recently completed 30-min underlying
bar's low, for a Call/"up" position, or high, for a Put/"down" position),
but a breach only actually triggers an exit if the option's bid AT that
moment is already above entry_ask (i.e. the trade is profitable right then).
A breach that happens while still at/below entry_ask is ignored -- keep
holding and look for the NEXT breach (the reference bucket keeps ratcheting
forward regardless). If no profitable breach ever occurs, flatten at 15:30
using the actual last bid, however far underwater that is -- no stop-loss
at all, by design (this is the whole point of the variant).

For each of the 279 current-config SPX candidates (ATM, $10 floor -- reused
from owl_variant_close05_results.csv for day/right/strike/entry_ask):
  1. Fetch the underlying's 1-min bars for the day (OWL /bars) and derive
     30-min high/low buckets.
  2. Fetch the option's intraday bid path (OWL quotes_at, every 30s from
     10:05:10 to 15:30:40).
  3. Walk 1-min underlying bars from 10:05 onward; at each breach candidate,
     look up the nearest option quote at/after that moment and only accept
     it as the exit if bid > entry_ask. Keep scanning past rejected
     (unprofitable) breaches.
  4. Also recompute the flat baseline (target/eod only) from this same
     freshly-pulled path, as a consistency check.

Resumable (skips days already in OUT_CSV). Run: python3 owl_variant_struct_tp_only.py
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
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN = config.OWL_TOKEN_FILE.read_text().strip()
BASE = 'https://owl-336052484516.us-central1.run.app'
CANDIDATES_CSV = '/tmp/scaled_target_candidates.csv'   # SPX, entry_ask>=10, n=279
OUT_CSV = Path('owl_variant_struct_tp_only_results.csv')
TARGET_MULT = 1.20
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_struct_tp_only.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlstructtp')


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
                time.sleep(4 * (attempt + 1))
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
    return set(df[df['error'].isna()]['day'])


def append_row(row, write_header):
    with open(OUT_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if write_header:
            w.writeheader()
        w.writerow(row)


def fetch_underlying_bars(day):
    data = owl_get(f'/api/v1/user/bars?symbol=SPX&period=1m&from={day}&to={day}&limit=1000')
    out = []
    for b in data.get('bars', []):
        t = datetime.fromtimestamp(b['t'] / 1000, tz=UTC).astimezone(NY).replace(tzinfo=None)
        out.append({'t': t, 'h': b['h'], 'l': b['l']})
    out.sort(key=lambda b: b['t'])
    return out


def build_30m_buckets(bars, day):
    buckets = {}
    start = datetime.strptime(f'{day} 09:30:00', '%Y-%m-%d %H:%M:%S')
    for i in range(12):
        bstart = start + timedelta(minutes=30 * i)
        bend = bstart + timedelta(minutes=30)
        in_bucket = [b for b in bars if bstart <= b['t'] < bend]
        if in_bucket:
            buckets[bend] = {'high': max(b['h'] for b in in_bucket), 'low': min(b['l'] for b in in_bucket)}
    return buckets


def reference_bucket(buckets, t):
    ended = [end for end in buckets if end <= t]
    return buckets[max(ended)] if ended else None


def nearest_quote_at_or_after(times, quotes, t):
    for ts, q in zip(times, quotes):
        ts_dt = datetime.strptime(ts, '%Y-%m-%d %H:%M:%S')
        if ts_dt >= t:
            return q.get('bid'), ts
    return None, None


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

        row_out = {'day': day, 'right': right, 'strike': strike, 'entry_ask': entry_ask, 'error': None}
        try:
            u_bars = fetch_underlying_bars(day)
            buckets = build_30m_buckets(u_bars, day)
        except Exception as e:
            log.error(f'{day}: underlying bars failed: {e}')
            row_out.update({'error': 'bars failed', 'base_exit': None, 'base_time': None, 'base_reason': None,
                             'tp_exit': None, 'tp_time': None, 'tp_reason': None})
            append_row(row_out, write_header)
            write_header = False
            continue

        occ = occ_symbol(day, right, strike)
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
                log.error(f'{day}: option batch failed: {e}')
                ok = False
                break
            all_quotes.extend(batch.get('results', []))
            time.sleep(0.4)

        if not ok:
            row_out.update({'error': 'option batch failed', 'base_exit': None, 'base_time': None, 'base_reason': None,
                             'tp_exit': None, 'tp_time': None, 'tp_reason': None})
            append_row(row_out, write_header)
            write_header = False
            continue

        # baseline: flat target/eod (consistency check vs owl_variant_close05_results.csv)
        base_exit, base_time, base_reason = None, None, None
        for ts, q in zip(times, all_quotes):
            bid = q.get('bid')
            if bid and bid >= target:
                base_exit, base_time, base_reason = bid, ts, 'target'
                break
        if base_exit is None:
            lastq = all_quotes[-1] if all_quotes else {}
            base_exit, base_time, base_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'

        # struct-as-take-profit-only: scan every candidate breach, accept only if bid > entry_ask
        entry_dt = datetime.strptime(f'{day} 10:04:00', '%Y-%m-%d %H:%M:%S')
        eod_dt = datetime.strptime(f'{day} 15:30:00', '%Y-%m-%d %H:%M:%S')
        tp_exit, tp_time, tp_reason = None, None, None
        for b in u_bars:
            bar_close = b['t'] + timedelta(minutes=1)
            if bar_close <= entry_dt or bar_close > eod_dt:
                continue
            ref = reference_bucket(buckets, bar_close)
            if ref is None:
                continue
            breached = (right == 'C' and b['l'] < ref['low']) or (right == 'P' and b['h'] > ref['high'])
            if not breached:
                continue
            price, ts = nearest_quote_at_or_after(times, all_quotes, bar_close)
            if price is not None and price > entry_ask:
                tp_exit, tp_time, tp_reason = price, ts, 'struct_takeprofit'
                break
            # breach while not profitable -- ignored, keep scanning for a later one
        if tp_exit is None:
            lastq = all_quotes[-1] if all_quotes else {}
            tp_exit, tp_time, tp_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod_no_profitable_breach'

        row_out.update({'base_exit': base_exit, 'base_time': base_time, 'base_reason': base_reason,
                         'tp_exit': tp_exit, 'tp_time': tp_time, 'tp_reason': tp_reason})
        append_row(row_out, write_header)
        write_header = False

        n_processed += 1
        base_pnl = (base_exit - entry_ask) * 100
        tp_pnl = (tp_exit - entry_ask) * 100
        log.info(f'[{n_processed}] {day} {right} {strike}@{entry_ask:.2f}: '
                  f'base={base_exit:.2f}@{base_time}({base_reason}) pnl=${base_pnl:+.0f}  |  '
                  f'tponly={tp_exit:.2f}@{tp_time}({tp_reason}) pnl=${tp_pnl:+.0f}')
        time.sleep(0.5)

    log.info('DONE.')


if __name__ == '__main__':
    main()
