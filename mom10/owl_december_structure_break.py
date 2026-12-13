"""
Build a December 2026 (12-01 .. 12-11) ledger for the 30-min structure-break
exit strategy, matching the live mom10 signal rule exactly (close(10:03)-
close(10:00) vs Wilder ATR(14) over [09:30,10:02], ATR_MULT=0.5, SPX, ATM
strike, $10 floor), since the existing backtest dataset (owl_variant_close05
_results.csv) only covers up to 2026-10-23 and doesn't reach December yet.

For each of the 9 December weekdays:
  1. Fetch underlying 1-min bars (OWL /bars) for the day.
  2. Compute ATR(14) + disp exactly as trade_mom10.py's update_signal() does;
     if |disp|/atr < 0.5, no signal that day (bot would not have entered).
  3. Strike = round(spot_at_~10:04 / 5) * 5 (ATM, $5 increments -- matches
     every strike actually seen in live_trades.csv and the historical
     candidates; OWL's /options/chain endpoint has no point-in-time 'at'
     param and only returns the CURRENT chain, so it can't be used for a
     historical day).
  4. Entry ask via quote_at at '{day} 10:04:10'. Apply the live $10 floor.
  5. Exit path via quotes_at (every 30s, 10:05:10-15:30:40). Compute both:
       - base: flat +20% target / 15:30 flatten (what's actually live today)
       - struct: 30-min structure-break exit (no target; the undelayed
         version from owl_variant_structure_break.py -- checks from entry,
         using the most recently completed 30-min underlying bar as the
         long/Call low or short/Put high reference, ratcheting every 30min)

Not resumable (only 9 days) -- just run straight through.
Run: python3 owl_december_structure_break.py
"""
import csv
import json
import time
import urllib.request
import urllib.error
import sys
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN = config.OWL_TOKEN_FILE.read_text().strip()
BASE = 'https://owl-336052484516.us-central1.run.app'
OUT_CSV = Path('owl_december_structure_break_results.csv')
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

ATR_PERIOD = 14
ATR_WINDOW_START = '09:30'
ATR_WINDOW_END = '10:02'
SIGNAL_BAR_OPEN = '10:00'
SIGNAL_BAR_CLOSE = '10:03'
ATR_MULT = 0.5
TARGET_MULT = 1.20
SPX_MIN_COST = 10.0

DAYS = ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-07',
        '2026-12-08', '2026-12-09', '2026-12-10', '2026-12-11']


def owl_get(path, retries=5, timeout=20):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(f'{BASE}{path}', headers={'Authorization': f'Bearer {TOKEN}'})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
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


def fetch_bars(day):
    data = owl_get(f'/api/v1/user/bars?symbol=SPX&period=1m&from={day}&to={day}&limit=1000')
    out = []
    for b in data.get('bars', []):
        t = datetime.fromtimestamp(b['t'] / 1000, tz=UTC).astimezone(NY).replace(tzinfo=None)
        out.append({'t': t, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c']})
    out.sort(key=lambda b: b['t'])
    return out


def compute_atr_wilder(bars_sorted):
    if len(bars_sorted) < ATR_PERIOD:
        return None
    trs, prev_close = [], None
    for b in bars_sorted:
        tr = (b['h'] - b['l']) if prev_close is None else max(b['h'] - b['l'], abs(b['h'] - prev_close), abs(b['l'] - prev_close))
        trs.append(tr)
        prev_close = b['c']
    atr = sum(trs[:ATR_PERIOD]) / ATR_PERIOD
    for tr in trs[ATR_PERIOD:]:
        atr = (atr * (ATR_PERIOD - 1) + tr) / ATR_PERIOD
    return atr


def by_hhmm(bars):
    return {b['t'].strftime('%H:%M'): b for b in bars}


def occ_symbol(day, right, strike):
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:SPXW{yymmdd}{right}{int(round(strike * 1000)):08d}'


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


def chunked(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def main():
    rows = []
    for day in DAYS:
        print(f'--- {day} ---', flush=True)
        try:
            bars = fetch_bars(day)
        except Exception as e:
            print(f'{day}: bars fetch failed: {e}')
            rows.append({'day': day, 'status': 'bars_fetch_failed'})
            continue
        if not bars:
            rows.append({'day': day, 'status': 'no_bars'})
            continue

        hhmm = by_hhmm(bars)
        atr_bars = sorted((b for b in bars if ATR_WINDOW_START <= b['t'].strftime('%H:%M') <= ATR_WINDOW_END),
                          key=lambda b: b['t'])
        atr = compute_atr_wilder(atr_bars)
        bar_open = hhmm.get(SIGNAL_BAR_OPEN)
        bar_close = hhmm.get(SIGNAL_BAR_CLOSE)
        if atr is None or bar_open is None or bar_close is None:
            rows.append({'day': day, 'status': 'insufficient_bars'})
            continue

        disp = bar_close['c'] - bar_open['c']
        ratio = abs(disp) / atr
        print(f'{day}: atr={atr:.3f} disp={disp:+.3f} ratio={ratio:.3f}', flush=True)
        if ratio < ATR_MULT:
            rows.append({'day': day, 'status': 'no_signal', 'atr': round(atr, 3), 'disp': round(disp, 3), 'ratio': round(ratio, 3)})
            continue

        right = 'C' if disp > 0 else 'P'
        spot_bar = hhmm.get('10:04') or bar_close
        strike = round(spot_bar['c'] / 5) * 5

        occ = occ_symbol(day, right, strike)
        try:
            entry_data = owl_get(f'/api/v1/user/options/quote_at?contract={occ}&at={day}%2010:04:10')
        except Exception as e:
            rows.append({'day': day, 'status': 'entry_quote_failed', 'right': right, 'strike': strike, 'error': str(e)})
            continue
        entry_ask = entry_data.get('ask')
        if not entry_ask:
            rows.append({'day': day, 'status': 'no_entry_ask', 'right': right, 'strike': strike})
            continue
        print(f'{day}: signal={right} strike={strike} entry_ask={entry_ask:.2f}', flush=True)
        if entry_ask < SPX_MIN_COST:
            rows.append({'day': day, 'status': 'filtered_below_10', 'right': right, 'strike': strike, 'entry_ask': entry_ask})
            continue

        target = entry_ask * TARGET_MULT
        times = []
        t = datetime.strptime(f'{day} 10:05:10', '%Y-%m-%d %H:%M:%S')
        end_t = datetime.strptime(f'{day} 15:30:40', '%Y-%m-%d %H:%M:%S')
        while t <= end_t:
            times.append(t.strftime('%Y-%m-%d %H:%M:%S'))
            t += timedelta(seconds=30)

        all_quotes = []
        ok = True
        for chunk in chunked(times, 480):
            items = [{'contract': occ, 'at': ts} for ts in chunk]
            try:
                batch = owl_post('/api/v1/user/options/quotes_at', {'items': items})
            except Exception as e:
                print(f'{day}: option batch failed: {e}')
                ok = False
                break
            all_quotes.extend(batch.get('results', []))
            time.sleep(0.4)

        if not ok:
            rows.append({'day': day, 'status': 'option_batch_failed', 'right': right, 'strike': strike, 'entry_ask': entry_ask})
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

        buckets = build_30m_buckets(bars, day)
        entry_dt = datetime.strptime(f'{day} 10:04:00', '%Y-%m-%d %H:%M:%S')
        eod_dt = datetime.strptime(f'{day} 15:30:00', '%Y-%m-%d %H:%M:%S')
        break_time = None
        for b in bars:
            bar_close_t = b['t'] + timedelta(minutes=1)
            if bar_close_t <= entry_dt or bar_close_t > eod_dt:
                continue
            ref = reference_bucket(buckets, bar_close_t)
            if ref is None:
                continue
            if right == 'C' and b['l'] < ref['low']:
                break_time = bar_close_t
                break
            if right == 'P' and b['h'] > ref['high']:
                break_time = bar_close_t
                break

        if break_time is not None:
            struct_exit, struct_time, struct_reason = None, None, None
            for ts, q in zip(times, all_quotes):
                ts_dt = datetime.strptime(ts, '%Y-%m-%d %H:%M:%S')
                if ts_dt >= break_time:
                    struct_exit, struct_time, struct_reason = q.get('bid'), ts, 'struct_break'
                    break
            if struct_exit is None:
                lastq = all_quotes[-1] if all_quotes else {}
                struct_exit, struct_time, struct_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'
        else:
            lastq = all_quotes[-1] if all_quotes else {}
            struct_exit, struct_time, struct_reason = (lastq.get('bid') or 0.0), (times[-1] if times else None), 'eod'

        base_pnl = (base_exit - entry_ask) * 100
        struct_pnl = (struct_exit - entry_ask) * 100
        print(f'{day}: base={base_exit:.2f}@{base_time}({base_reason}) pnl=${base_pnl:+.0f}  |  '
              f'struct={struct_exit:.2f}@{struct_time}({struct_reason}) pnl=${struct_pnl:+.0f}', flush=True)

        rows.append({'day': day, 'status': 'ok', 'right': right, 'strike': strike, 'entry_ask': entry_ask,
                     'base_exit': base_exit, 'base_time': base_time, 'base_reason': base_reason, 'base_pnl': base_pnl,
                     'struct_exit': struct_exit, 'struct_time': struct_time, 'struct_reason': struct_reason, 'struct_pnl': struct_pnl})
        time.sleep(0.3)

    fieldnames = ['day', 'status', 'right', 'strike', 'entry_ask',
                  'base_exit', 'base_time', 'base_reason', 'base_pnl',
                  'struct_exit', 'struct_time', 'struct_reason', 'struct_pnl', 'atr', 'disp', 'ratio', 'error']
    with open(OUT_CSV, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, '') for k in fieldnames})
    print(f'DONE. {len(rows)} rows written to {OUT_CSV}')


if __name__ == '__main__':
    main()
