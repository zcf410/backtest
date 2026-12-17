"""
Paced retry for the 139 days owl_variant_dynamic_gex.py couldn't get on its
first pass -- those hit OWL's real rate limit building never-before-
requested gex_walls days (same "20/hour" cap seen earlier this session),
and the tight internal retry loop just burned through the whole retry
budget hitting 429 repeatedly instead of actually waiting for the window.
This paces ONE DAY per PACE_SECS=220 (~16/hour, safely under the cap) with
single-attempt GETs (no tight internal retry), appending successes to the
SAME owl_variant_dynamic_gex_results.csv so the two runs combine into one
file covering as much of the 279 as possible.

Run: python3 owl_variant_dynamic_gex_retry_paced.py (expect ~139*220s = ~8.5h)
"""
import sys
import time
import logging
import pandas as pd
from pathlib import Path

import owl_variant_dynamic_gex as m

FAILED_CSV = '/tmp/dynamic_gex_failed_days.csv'
PACE_SECS = 220

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('owl_variant_dynamic_gex_retry_paced.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('owldyngexretry')


def owl_get_once(path):
    import urllib.request
    req = urllib.request.Request(f'{m.BASE}{path}', headers={'Authorization': f'Bearer {m.TOKEN}'})
    with urllib.request.urlopen(req, timeout=30) as resp:
        import json
        return json.loads(resp.read())


def fetch_gex_series_once(day):
    data = owl_get_once(f'/api/v1/user/options/gex_walls?underlying=SPX&t=10:00&day={day}')
    rows = data.get('rows', [])
    out = []
    for r in rows:
        if r.get('t') is None or r.get('net') is None:
            continue
        hh, mm = r['t'].split(':')
        from datetime import datetime
        out.append((datetime.strptime(f'{day} {hh}:{mm}:00', '%Y-%m-%d %H:%M:%S'), r['net']))
    out.sort(key=lambda x: x[0])
    return out


def fetch_underlying_bars_once(day):
    data = owl_get_once(f'/api/v1/user/bars?symbol=SPX&period=1m&from={day}&to={day}&limit=1000')
    from datetime import datetime
    out = []
    for b in data.get('bars', []):
        t = datetime.fromtimestamp(b['t'] / 1000, tz=m.UTC).astimezone(m.NY).replace(tzinfo=None)
        out.append({'t': t, 'h': b['h'], 'l': b['l']})
    out.sort(key=lambda b: b['t'])
    return out


def already_done():
    if not m.OUT_CSV.exists():
        return set()
    df = pd.read_csv(m.OUT_CSV)
    return set(df[df['error'].isna()]['day'])


def main():
    from datetime import datetime, timedelta

    failed = pd.read_csv(FAILED_CSV)['day'].tolist()
    cands = pd.read_csv(m.CANDIDATES_CSV).set_index('day')
    done = already_done()
    todo = [d for d in failed if d not in done]
    log.info(f'{len(failed)} failed days, {len(done)} already recovered, {len(todo)} to go '
             f'-- pacing at one per {PACE_SECS}s, ETA ~{len(todo)*PACE_SECS/3600:.1f}h.')

    write_header = not m.OUT_CSV.exists()
    for i, day in enumerate(todo):
        row = cands.loc[day]
        right, strike, entry_ask = row['right'], row['strike'], row['entry_ask']
        row_out = {'day': day, 'right': right, 'strike': strike, 'entry_ask': entry_ask, 'error': None}
        try:
            gex_series = fetch_gex_series_once(day)
            u_bars = fetch_underlying_bars_once(day)
            buckets = m.build_30m_buckets(u_bars, day)
        except Exception as e:
            row_out.update({'error': f'gex/bars: {e}', 'base_exit': None, 'base_time': None, 'base_reason': None,
                             'dyn_exit': None, 'dyn_time': None, 'dyn_reason': None})
            m.append_row(row_out, write_header)
            write_header = False
            log.warning(f'[{i+1}/{len(todo)}] {day}: {e} -- will show as not-done, rerun later to retry.')
            time.sleep(PACE_SECS)
            continue

        occ = m.occ_symbol(day, right, strike)
        target = entry_ask * m.TARGET_MULT
        times = []
        t = datetime.strptime(f'{day} 10:05:10', '%Y-%m-%d %H:%M:%S')
        end = datetime.strptime(f'{day} 15:30:40', '%Y-%m-%d %H:%M:%S')
        while t <= end:
            times.append(t.strftime('%Y-%m-%d %H:%M:%S'))
            t += timedelta(seconds=30)

        all_quotes = []
        ok = True
        for chunk in m.chunked(times, 480):
            items = [{'contract': occ, 'at': ts} for ts in chunk]
            try:
                batch = m.owl_post('/api/v1/user/options/quotes_at', {'items': items})
            except Exception as e:
                ok = False
                break
            all_quotes.extend(batch.get('results', []))
            time.sleep(0.4)

        if not ok:
            row_out.update({'error': 'option batch failed', 'base_exit': None, 'base_time': None, 'base_reason': None,
                             'dyn_exit': None, 'dyn_time': None, 'dyn_reason': None})
            m.append_row(row_out, write_header)
            write_header = False
            log.warning(f'[{i+1}/{len(todo)}] {day}: option batch failed.')
            time.sleep(PACE_SECS)
            continue

        base_exit, base_time, base_reason = None, None, None
        for ts, q in zip(times, all_quotes):
            bid = q.get('bid')
            if bid and bid >= target:
                base_exit, base_time, base_reason = bid, ts, 'target'
                break
        if base_exit is None:
            lastq = all_quotes[-1] if all_quotes else {}
            base_exit, base_time, base_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'

        eod_dt = datetime.strptime(f'{day} 15:30:00', '%Y-%m-%d %H:%M:%S')
        entry_dt = datetime.strptime(f'{day} 10:04:00', '%Y-%m-%d %H:%M:%S')
        bars_by_close = sorted(((b['t'] + timedelta(minutes=1), b) for b in u_bars
                                 if entry_dt < (b['t'] + timedelta(minutes=1)) <= eod_dt), key=lambda x: x[0])

        dyn_exit, dyn_time, dyn_reason = None, None, None
        bar_idx = 0
        for ts, q in zip(times, all_quotes):
            bid = q.get('bid')
            if bid is None:
                continue
            ts_dt = datetime.strptime(ts, '%Y-%m-%d %H:%M:%S')
            cur_gex = m.gex_at(gex_series, ts_dt)
            if cur_gex is not None and cur_gex < 0:
                if bid >= target:
                    dyn_exit, dyn_time, dyn_reason = bid, ts, 'quick_target_negGEX'
                    break
                continue
            breached_profitable = False
            while bar_idx < len(bars_by_close) and bars_by_close[bar_idx][0] <= ts_dt:
                bclose, b = bars_by_close[bar_idx]
                ref = m.reference_bucket(buckets, bclose)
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
        m.append_row(row_out, write_header)
        write_header = False

        base_pnl = (base_exit - entry_ask) * 100
        dyn_pnl = (dyn_exit - entry_ask) * 100
        log.info(f'[{i+1}/{len(todo)}] {day}: base=${base_pnl:+.0f}  dyn=${dyn_pnl:+.0f} ({dyn_reason})')
        time.sleep(PACE_SECS)

    log.info('DONE.')


if __name__ == '__main__':
    main()
