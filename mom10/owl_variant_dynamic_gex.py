"""
Exit variant: DYNAMIC gamma regime instead of a fixed entry-time GEX
snapshot. Previous tests classified each trade's regime ONCE using net GEX
at ~10:03 (entry time) and locked in a single exit rule for the whole day.
This variant re-checks the CURRENT net GEX (OWL /gex_walls, 3-min grid)
at every decision point and switches rule live:
  - Currently negative GEX (turbulent/short-gamma) -> base rule: exit the
    instant bid >= entry_ask*1.20 (quick target, matches the regime found
    to favor "take it while you can").
  - Currently positive GEX (pinned/long-gamma) -> struct-take-profit-only
    rule: only exit on a 30-min structure break that's ALSO already
    profitable (bid > entry_ask) -- matches the regime found to favor
    letting a real trend run.
  - Neither ever fires -> flatten at 15:30 using the last bid, same EOD
    fallback as every other variant this session.
A regime flip mid-day changes which check is "live" from that point on --
e.g. if GEX flips from positive to negative while holding, the quick-target
check switches on even if structure never broke.

For each of the 279 current-config SPX candidates (ATM, $10 floor), fetches
THREE things and recomputes from scratch: (1) full-day net GEX series
(mostly already OWL-server-cached from this session's earlier GEX pulls --
expect fast "cached":true responses, not the 429s hit when those days were
first ever requested), (2) underlying 1-min bars for the 30-min structure
buckets, (3) the option's 30s bid grid. Also recomputes the flat base
baseline from the same freshly-pulled option path as a consistency check.

Resumable (skips days already in OUT_CSV). Run: python3 owl_variant_dynamic_gex.py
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
OUT_CSV = Path('owl_variant_dynamic_gex_results.csv')
TARGET_MULT = 1.20
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_dynamic_gex.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owldyngex')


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
                time.sleep(8 * (attempt + 1))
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


def fetch_gex_series(day):
    """Full-day net GEX at OWL's native 3-min grid, as sorted (datetime, net) pairs."""
    data = owl_get(f'/api/v1/user/options/gex_walls?underlying=SPX&t=10:00&day={day}')
    rows = data.get('rows', [])
    out = []
    for r in rows:
        if r.get('t') is None or r.get('net') is None:
            continue
        hh, mm = r['t'].split(':')
        out.append((datetime.strptime(f'{day} {hh}:{mm}:00', '%Y-%m-%d %H:%M:%S'), r['net']))
    out.sort(key=lambda x: x[0])
    return out


def gex_at(gex_series, t):
    """Most recent GEX reading at or before t; None if t is before the first reading."""
    val = None
    for ts, net in gex_series:
        if ts <= t:
            val = net
        else:
            break
    return val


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
            gex_series = fetch_gex_series(day)
            u_bars = fetch_underlying_bars(day)
            buckets = build_30m_buckets(u_bars, day)
        except Exception as e:
            log.error(f'{day}: gex/bars fetch failed: {e}')
            row_out.update({'error': 'gex/bars failed', 'base_exit': None, 'base_time': None, 'base_reason': None,
                             'dyn_exit': None, 'dyn_time': None, 'dyn_reason': None})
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
                             'dyn_exit': None, 'dyn_time': None, 'dyn_reason': None})
            append_row(row_out, write_header)
            write_header = False
            continue

        # baseline: flat target/eod (consistency check)
        base_exit, base_time, base_reason = None, None, None
        for ts, q in zip(times, all_quotes):
            bid = q.get('bid')
            if bid and bid >= target:
                base_exit, base_time, base_reason = bid, ts, 'target'
                break
        if base_exit is None:
            lastq = all_quotes[-1] if all_quotes else {}
            base_exit, base_time, base_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'

        # dynamic: regime re-evaluated at every 30s tick; structure breach tracked
        # from the underlying bars (only matters while currently in positive-GEX mode).
        eod_dt = datetime.strptime(f'{day} 15:30:00', '%Y-%m-%d %H:%M:%S')
        entry_dt = datetime.strptime(f'{day} 10:04:00', '%Y-%m-%d %H:%M:%S')
        bars_by_close = [(b['t'] + timedelta(minutes=1), b) for b in u_bars
                          if entry_dt < (b['t'] + timedelta(minutes=1)) <= eod_dt]
        bars_by_close.sort(key=lambda x: x[0])

        dyn_exit, dyn_time, dyn_reason = None, None, None
        bar_idx = 0  # pointer into bars_by_close, advanced as time passes
        for ts, q in zip(times, all_quotes):
            bid = q.get('bid')
            if bid is None:
                continue
            ts_dt = datetime.strptime(ts, '%Y-%m-%d %H:%M:%S')
            cur_gex = gex_at(gex_series, ts_dt)
            if cur_gex is not None and cur_gex < 0:
                if bid >= target:
                    dyn_exit, dyn_time, dyn_reason = bid, ts, 'quick_target_negGEX'
                    break
                continue
            # positive (or unknown -- default to the structure-check side rather than
            # the quick-target side, since positive-GEX was the regime this was built for)
            breached_profitable = False
            while bar_idx < len(bars_by_close) and bars_by_close[bar_idx][0] <= ts_dt:
                bclose, b = bars_by_close[bar_idx]
                ref = reference_bucket(buckets, bclose)
                bar_idx += 1
                if ref is None:
                    continue
                if (right == 'C' and b['l'] < ref['low']) or (right == 'P' and b['h'] > ref['high']):
                    if bid > entry_ask:
                        breached_profitable = True
            if breached_profitable:
                dyn_exit, dyn_time, dyn_reason = bid, ts, 'struct_takeprofit_posGEX'
                break
        if dyn_exit is None:
            lastq = all_quotes[-1] if all_quotes else {}
            dyn_exit, dyn_time, dyn_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'

        row_out.update({'base_exit': base_exit, 'base_time': base_time, 'base_reason': base_reason,
                         'dyn_exit': dyn_exit, 'dyn_time': dyn_time, 'dyn_reason': dyn_reason})
        append_row(row_out, write_header)
        write_header = False

        n_processed += 1
        base_pnl = (base_exit - entry_ask) * 100
        dyn_pnl = (dyn_exit - entry_ask) * 100
        log.info(f'[{n_processed}] {day} {right} {strike}@{entry_ask:.2f}: '
                  f'base={base_exit:.2f}@{base_time}({base_reason}) pnl=${base_pnl:+.0f}  |  '
                  f'dyn={dyn_exit:.2f}@{dyn_time}({dyn_reason}) pnl=${dyn_pnl:+.0f}')
        time.sleep(0.5)

    log.info('DONE.')


if __name__ == '__main__':
    main()
