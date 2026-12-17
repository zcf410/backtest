"""
Exit variant: hold with no stop until the trade first reaches +20% (T1).
At T1, place a resting limit-sell at +50% (entry_ask*1.50). Computes BOTH
of the following from the same pulled path, to directly compare the effect
of the protective floor:
  - hybrid_nofloor: +50% target or 15:30 EOD only, nothing in between --
    if +50% is never hit, holds all the way to 15:30 no matter how far
    price has fallen back in the meantime.
  - hybrid_floor: same +50% resting target, but ALSO actively polls every
    30s for a protective floor at the +20% level -- if bid ever drops back
    below entry_ask*1.20 after having reached it, exits immediately at the
    then-current bid (locks in roughly the +20% gain instead of risking
    giving it all back waiting for +50% or 15:30).

If the trade never reaches +20% in the first place, both variants degrade
to a plain EOD flatten -- identical to the current live rule's EOD branch.

For each of the 279 current-config SPX candidates (ATM, $10 floor -- reused
from owl_variant_close05_results.csv for day/right/strike/entry_ask),
re-scan the full intraday bid path (quotes_at, every 30s from 10:05:10 to
15:30:40) ONCE and compute:
  - base: flat +20% target / 15:30 flatten (no hold-for-more) -- consistency
    check vs owl_variant_close05_results.csv ($31,255 expected).
  - hybrid: the new target20_then50_floor rule described above.

Resumable (skips days already in OUT_CSV). Run: python3 owl_variant_target20_then50_floor.py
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
TOKEN = config.OWL_TOKEN_FILE.read_text().strip()
BASE = 'https://owl-336052484516.us-central1.run.app'
CANDIDATES_CSV = '/tmp/scaled_target_candidates.csv'   # SPX, entry_ask>=10, n=279
OUT_CSV = Path('owl_variant_target20_then50_floor_results.csv')
TARGET_MULT = 1.20
UPSIDE_MULT = 1.50

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_target20_then50_floor.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owl2050')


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
        target20 = entry_ask * TARGET_MULT
        target50 = entry_ask * UPSIDE_MULT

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
            row_out.update({'error': 'batch failed', 'base_exit': None, 'base_time': None, 'base_reason': None,
                             'nofloor_exit': None, 'nofloor_time': None, 'nofloor_reason': None,
                             'floor_exit': None, 'floor_time': None, 'floor_reason': None})
            append_row(row_out, write_header)
            write_header = False
            continue

        # base: flat +20% / 15:30
        base_exit, base_time, base_reason, t1_idx = None, None, None, None
        for i, (ts, q) in enumerate(zip(times, all_quotes)):
            bid = q.get('bid')
            if bid and bid >= target20:
                base_exit, base_time, base_reason = bid, ts, 'target'
                t1_idx = i
                break
        if base_exit is None:
            lastq = all_quotes[-1] if all_quotes else {}
            base_exit, base_time, base_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'

        if t1_idx is None:
            nofloor_exit, nofloor_time, nofloor_reason = base_exit, base_time, 'eod_never_hit_target'
            floor_exit, floor_time, floor_reason = base_exit, base_time, 'eod_never_hit_target'
        else:
            # nofloor: +50% target or 15:30 only, nothing in between
            nofloor_exit, nofloor_time, nofloor_reason = None, None, None
            for ts, q in zip(times[t1_idx:], all_quotes[t1_idx:]):
                bid = q.get('bid')
                if bid and bid >= target50:
                    nofloor_exit, nofloor_time, nofloor_reason = target50, ts, 'target50'   # resting limit -> exact fill
                    break
            if nofloor_exit is None:
                lastq = all_quotes[-1] if all_quotes else {}
                nofloor_exit, nofloor_time, nofloor_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod_after_target'

            # floor: same +50% target, but 30s poll exits immediately if price gives back below +20%
            floor_exit, floor_time, floor_reason = None, None, None
            for ts, q in zip(times[t1_idx:], all_quotes[t1_idx:]):
                bid = q.get('bid')
                if not bid:
                    continue
                if bid >= target50:
                    floor_exit, floor_time, floor_reason = target50, ts, 'target50'
                    break
                if bid < target20:
                    floor_exit, floor_time, floor_reason = bid, ts, 'floor_break'   # active poll -> market sell at observed bid
                    break
            if floor_exit is None:
                lastq = all_quotes[-1] if all_quotes else {}
                floor_exit, floor_time, floor_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod_after_target'

        row_out.update({'base_exit': base_exit, 'base_time': base_time, 'base_reason': base_reason,
                         'nofloor_exit': nofloor_exit, 'nofloor_time': nofloor_time, 'nofloor_reason': nofloor_reason,
                         'floor_exit': floor_exit, 'floor_time': floor_time, 'floor_reason': floor_reason,
                         't1_time': base_time if t1_idx is not None else None})
        append_row(row_out, write_header)
        write_header = False

        n_processed += 1
        base_pnl = (base_exit - entry_ask) * 100
        nofloor_pnl = (nofloor_exit - entry_ask) * 100
        floor_pnl = (floor_exit - entry_ask) * 100
        log.info(f'[{n_processed}] {day} {right} {strike}@{entry_ask:.2f}: '
                  f'base={base_exit:.2f}({base_reason}) pnl=${base_pnl:+.0f}  |  '
                  f'nofloor={nofloor_exit:.2f}({nofloor_reason}) pnl=${nofloor_pnl:+.0f}  |  '
                  f'floor={floor_exit:.2f}({floor_reason}) pnl=${floor_pnl:+.0f}')
        time.sleep(0.5)

    log.info('DONE.')


if __name__ == '__main__':
    main()
