"""
Variant of owl_variant_structure_break.py: DELAY the start of structure-break
checking until the first 30-min bar AFTER entry has completed (10:30), instead
of immediately using the pre-entry 09:30-10:00 bar as the reference. The
undelayed version found 82/279 trades got stopped out within 30 min of entry
(the tight pre-signal 09:30-10:00 range gets breached almost immediately by
normal 0DTE noise) for a combined -$39,530 at just 6.1% win rate, while the
other 197 trades that survived past 30 min netted +$57,040 at 48.2% win rate.
This variant tests whether skipping that early-noise window recovers the
difference.

Same rule otherwise: for a long/Call ("up") position, exit if the underlying
trades below the reference bar's LOW; for a Put ("down") position, exit if it
trades above the reference bar's HIGH. No profit target. Reference bar
ratchets forward every 30 min (10:00-10:30, then 10:30-11:00, ...). Hold to
15:30 flatten if it never breaks.

'base' in the output is still the flat target/eod baseline (recomputed from
this same freshly-pulled bid path) -- kept only as a consistency check
against owl_variant_close05_results.csv, not part of the new rule.

For each of the 279 current-config SPX candidates (ATM, $10 floor -- reused
from owl_variant_close05_results.csv for day/right/strike/entry_ask):
  1. Fetch the underlying's 1-min bars for the day (OWL /bars) and derive the
     30-min high/low buckets from them.
  2. Fetch the option's intraday bid path (OWL quotes_at, every 30s from
     10:05:10 to 15:30:40) -- same grid as the other exit variants this
     session, used both to re-check the +20% target and to price a
     structure-break exit at the nearest available quote.
  3. Walk the 1-min bars from 10:05 onward; at each bar's close, find the
     current reference 30-min bar (the last one that ended at/before this
     bar's close) and check breach. Compare the breach time (if any) against
     the baseline target-hit time -- whichever happens first wins. 15:30
     flatten remains the fallback if neither ever triggers.
  4. Also recompute the flat baseline (target/eod only, no stop) from this
     same freshly-pulled bid path, as a consistency check against
     owl_variant_close05_results.csv.

Resumable (skips days already in OUT_CSV). Run: python3 owl_variant_structure_break.py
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
TOKEN = config.OWL_TOKEN_FILE.read_text().strip()   # shared by all 4 bots and their tests -- see config.py at repo root
BASE = 'https://owl-336052484516.us-central1.run.app'
CANDIDATES_CSV = '/tmp/scaled_target_candidates.csv'   # SPX, entry_ask>=10, n=279 -- same set as the other exit variants
OUT_CSV = Path('owl_variant_structure_break_delayed_results.csv')
TARGET_MULT = 1.20

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_structure_break_delayed.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owlstructdelay')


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


NY = ZoneInfo('America/New_York')


def fetch_underlying_bars(day):
    """Timestamps come back as UTC epoch ms -- convert to naive US/Eastern to
    line up with the plain 'day HH:MM:SS' ET strings used everywhere else in
    this script (bucket boundaries, entry/eod cutoffs, quote grid)."""
    data = owl_get(f'/api/v1/user/bars?symbol=SPX&period=1m&from={day}&to={day}&limit=1000')
    out = []
    for b in data.get('bars', []):
        t = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY).replace(tzinfo=None)
        out.append({'t': t, 'h': b['h'], 'l': b['l']})
    out.sort(key=lambda b: b['t'])
    return out


def build_30m_buckets(bars, day):
    """bucket end-time -> {high, low} from 09:30 to 15:30."""
    buckets = {}
    start = datetime.strptime(f'{day} 09:30:00', '%Y-%m-%d %H:%M:%S')
    for i in range(12):   # 12 * 30min = 09:30 -> 15:30
        bstart = start + timedelta(minutes=30 * i)
        bend = bstart + timedelta(minutes=30)
        in_bucket = [b for b in bars if bstart <= b['t'] < bend]
        if in_bucket:
            buckets[bend] = {'high': max(b['h'] for b in in_bucket), 'low': min(b['l'] for b in in_bucket)}
    return buckets


def reference_bucket(buckets, t):
    """Most recently completed 30-min bucket as of time t (bucket end <= t)."""
    ended = [end for end in buckets if end <= t]
    if not ended:
        return None
    return buckets[max(ended)]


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
                             'stop_exit': None, 'stop_time': None, 'stop_reason': None})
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
                             'stop_exit': None, 'stop_time': None, 'stop_reason': None})
            append_row(row_out, write_header)
            write_header = False
            continue

        # baseline: target / eod only (consistency check vs owl_variant_close05_results.csv)
        base_exit, base_time, base_reason = None, None, None
        for ts, q in zip(times, all_quotes):
            bid = q.get('bid')
            if bid and bid >= target:
                base_exit, base_time, base_reason = bid, ts, 'target'
                break
        if base_exit is None:
            lastq = all_quotes[-1] if all_quotes else {}
            base_exit, base_time, base_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'

        # structure-break stop: walk 1-min underlying bars, find first breach time.
        # Delayed start: don't check until the first 30-min bar AFTER entry (10:00-10:30)
        # has itself completed at 10:30 -- skips using the tight pre-entry 09:30-10:00
        # bar as a reference, which the undelayed variant found gets breached by normal
        # noise almost immediately after entry.
        first_check_dt = datetime.strptime(f'{day} 10:30:00', '%Y-%m-%d %H:%M:%S')
        eod_dt = datetime.strptime(f'{day} 15:30:00', '%Y-%m-%d %H:%M:%S')
        break_time = None
        for b in u_bars:
            bar_close = b['t'] + timedelta(minutes=1)
            if bar_close <= first_check_dt or bar_close > eod_dt:
                continue
            ref = reference_bucket(buckets, bar_close)
            if ref is None:
                continue
            if right == 'C' and b['l'] < ref['low']:
                break_time = bar_close
                break
            if right == 'P' and b['h'] > ref['high']:
                break_time = bar_close
                break

        # notarget: NO profit target at all -- exit only on structure break, else hold to 15:30 flatten.
        if break_time is not None:
            stop_price, stop_ts = nearest_quote_at_or_after(times, all_quotes, break_time)
            if stop_price is not None:
                stop_exit, stop_time, stop_reason = stop_price, stop_ts, 'struct_break'
            else:
                lastq = all_quotes[-1] if all_quotes else {}
                stop_exit, stop_time, stop_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'
        else:
            lastq = all_quotes[-1] if all_quotes else {}
            stop_exit, stop_time, stop_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'

        row_out.update({'base_exit': base_exit, 'base_time': base_time, 'base_reason': base_reason,
                         'stop_exit': stop_exit, 'stop_time': stop_time, 'stop_reason': stop_reason})
        append_row(row_out, write_header)
        write_header = False

        n_processed += 1
        base_pnl = (base_exit - entry_ask) * 100
        stop_pnl = (stop_exit - entry_ask) * 100
        log.info(f'[{n_processed}] {day} {right} {strike}@{entry_ask:.2f}: '
                  f'base={base_exit:.2f}@{base_time}({base_reason}) pnl=${base_pnl:+.0f}  |  '
                  f'struct={stop_exit:.2f}@{stop_time}({stop_reason}) pnl=${stop_pnl:+.0f}')
        time.sleep(0.5)

    log.info('DONE.')


if __name__ == '__main__':
    main()
