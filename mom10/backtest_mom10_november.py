"""
ATR-Momentum (mom10) backtest for November 2026, faithfully mirroring the CURRENT
live bot (trade_mom10.py, as of 2026-11-19's "refined" signal) rather than
re-deriving or approximating any constant:

  ATR:      Wilder ATR(14) of 1-min SPX true range, computed over ALL bars in the
            [09:30, 10:02] ET window (trade_mom10.ATR_WINDOW_START/END) -- matches
            compute_atr() in trade_mom10.py exactly (first 14 TRs simple-averaged
            as the Wilder seed, then Wilder-smoothed over any remaining bars in the
            window, i.e. up to 33 bars on a normal day). Needs >=14 bars or there's
            no ATR that day (data gap, not a no-signal day).
  Signal:   disp = close(10:03 bar) - close(10:00 bar); threshold = 0.5 * ATR
            (trade_mom10.ATR_MULT). |disp| < threshold -> no signal, not a trade.
            disp > 0 -> CALL, disp < 0 -> PUT (trade_mom10.update_signal).
  Strike:   ATM = nearest actual-OWL-priced strike to the reference spot (the most
            recently closed underlying bar at entry, i.e. the 10:03 bar's close) --
            probed outward in $5 steps (standard SPXW weekly increment) from the
            rounded target since there's no historical IBKR chain to query for an
            expired date; this mirrors nearest_strike() picking from the live
            chain's real listed strikes, just using "has real OWL prints" as the
            availability test instead.
  Entry:    ask via OWL's historical options/quote_at at 10:04:10 ET (same
            convention already validated in this repo's owl_full_backtest.py,
            whose docstring ties it to the live-tool reconciliation cited in
            trade_mom10.py's own module header). SPX_MIN_COST=$10 floor: ask<$10
            -> no trade today (cost floor), not a $0 trade.
  Size:     contracts = max(1, floor($1000 / (ask*100))) -- TRADE_DOLLARS, scale 1.0
            (MOM10_SCALE from config.py intentionally ignored per task spec).
  Exit:     poll bid via OWL's options/quotes_at every 30s from 10:05:10 to
            15:30:40 ET (TARGET_MULT=1.20 target; EOD_FLATTEN_TIME=15:30); first
            bid >= entry_ask*1.20 wins, else flatten using the last available bid
            at/near 15:30.

Trading days: the same 19 November 2026 sessions Iron-Condor's existing backtest
covers in blended_portfolio_data.json (2026-11-02 .. 2026-11-27, Thanksgiving
11-26 excluded, 11-28 NOT included since IC's own extension stops at 11-27) --
chosen for day-for-day consistency across the blended COMBINED series.

Output: mom10_november_trades.json (full diagnostic rows, traded + skipped) and
mom10_november_trades.csv (same, flat). The {day, strategy, symbol, pnl_dollar}
rows actually merged into blended_portfolio_data.json are derived from rows with
status == 'traded' only.
"""
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

TOKEN_FILE = config.OWL_TOKEN_FILE
BASE = 'https://owl-336052484516.us-central1.run.app'
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

# --- constants copied verbatim from mom10/trade_mom10.py ---
ATR_PERIOD = 14
ATR_WINDOW_START = '09:30'
ATR_WINDOW_END = '10:02'
SIGNAL_BAR_OPEN = '10:00'
SIGNAL_BAR_CLOSE = '10:03'
ATR_MULT = 0.5
TARGET_MULT = 1.20
SPX_MIN_COST = 10.0
TRADE_DOLLARS = 1000
EOD_FLATTEN_TIME_STR = '15:30'
ENTRY_QUOTE_TIME = '10:04:10'
STRIKE_STEP = 5.0

NOV_DAYS = ['2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06',
            '2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13',
            '2026-11-16', '2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20',
            '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-27']


def owl_get(path, retries=5):
    token = TOKEN_FILE.read_text().strip()
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(f'{BASE}{path}', headers={'Authorization': f'Bearer {token}'})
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
    raise RuntimeError(f'owl_get failed for {path}: {last}')


def owl_post(path, payload, retries=6):
    token = TOKEN_FILE.read_text().strip()
    data = json.dumps(payload).encode()
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(f'{BASE}{path}', data=data, method='POST',
                                          headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'})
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
    raise RuntimeError(f'owl_post failed for {path}: {last}')


def underlying_bars(symbol, day):
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    data = owl_get(f'/api/v1/user/bars?symbol={symbol}&period=1m&from={day}&to={tomorrow}&limit=5000')
    out = {}
    for b in data.get('bars', []):
        d = datetime.fromtimestamp(b['t'] / 1000, tz=UTC).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = {'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c']}
    return out  # HH:MM -> OHLC


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def compute_atr_wilder(bars_in_window_sorted):
    """Verbatim port of trade_mom10.compute_atr: first ATR_PERIOD true ranges
    simple-averaged as the Wilder seed, then Wilder-smoothed over any bars
    beyond that within the same window. Returns None if < ATR_PERIOD bars."""
    if len(bars_in_window_sorted) < ATR_PERIOD:
        return None
    trs = []
    prev_close = None
    for b in bars_in_window_sorted:
        if prev_close is None:
            tr = b['h'] - b['l']
        else:
            tr = max(b['h'] - b['l'], abs(b['h'] - prev_close), abs(b['l'] - prev_close))
        trs.append(tr)
        prev_close = b['c']
    atr = sum(trs[:ATR_PERIOD]) / ATR_PERIOD
    for tr in trs[ATR_PERIOD:]:
        atr = (atr * (ATR_PERIOD - 1) + tr) / ATR_PERIOD
    return atr


def occ_symbol(day, right, strike):
    yymmdd = day.replace('-', '')[2:]
    return f'O:SPXW{yymmdd}{right}{int(round(strike * 1000)):08d}'


def probe_strike_for_quote(day, right, target):
    """Nearest $5-step strike to `target` that actually has a real OWL quote
    at the entry timestamp -- no historical IBKR chain available for an
    expired date, so availability-of-real-prints is the discovery mechanism
    (same approach already used in fade/backtest_fade_november.py)."""
    target_rounded = round(target / STRIKE_STEP) * STRIKE_STEP
    for offset_steps in range(0, 21):
        for sign in ((1, -1) if offset_steps else (1,)):
            strike = target_rounded + sign * offset_steps * STRIKE_STEP
            occ = occ_symbol(day, right, strike)
            try:
                q = owl_get(f'/api/v1/user/options/quote_at?contract={occ}&at={urllib.parse.quote(day + " " + ENTRY_QUOTE_TIME)}')
            except Exception:
                continue
            if q.get('ask') and q.get('bid'):
                return strike, occ, q
    return None, None, None


def poll_exit(occ, day, entry_ask):
    target = entry_ask * TARGET_MULT
    times = []
    t = datetime.strptime(f'{day} 10:05:10', '%Y-%m-%d %H:%M:%S')
    end = datetime.strptime(f'{day} {EOD_FLATTEN_TIME_STR}:40', '%Y-%m-%d %H:%M:%S')
    while t <= end:
        times.append(t.strftime('%Y-%m-%d %H:%M:%S'))
        t += timedelta(seconds=30)

    all_quotes = []
    for i in range(0, len(times), 480):
        chunk = times[i:i + 480]
        items = [{'contract': occ, 'at': ts} for ts in chunk]
        batch = owl_post('/api/v1/user/options/quotes_at', {'items': items})
        all_quotes.extend(batch.get('results', []))
        time.sleep(0.3)

    for ts, q in zip(times, all_quotes):
        bid = q.get('bid')
        if bid and bid >= target:
            return bid, ts, True
    last_bid = None
    last_ts = times[-1] if times else None
    for ts, q in zip(times, all_quotes):
        if q.get('bid'):
            last_bid, last_ts = q['bid'], ts
    return last_bid, last_ts, False


def run_day(day):
    bars = underlying_bars('SPX', day)
    if not bars:
        return {'day': day, 'status': 'no_underlying_bars'}

    atr_window = sorted((t, b) for t, b in bars.items() if ATR_WINDOW_START <= t <= ATR_WINDOW_END)
    atr_bars_sorted = [b for _, b in atr_window]
    atr = compute_atr_wilder(atr_bars_sorted)
    if atr is None:
        return {'day': day, 'status': 'insufficient_atr_bars', 'n_atr_bars': len(atr_bars_sorted)}

    bar_open = bars.get(SIGNAL_BAR_OPEN)
    bar_close = bars.get(SIGNAL_BAR_CLOSE)
    if bar_open is None or bar_close is None:
        return {'day': day, 'status': 'missing_signal_bar', 'atr': round(atr, 4),
                'have_1000': bar_open is not None, 'have_1003': bar_close is not None}

    disp = bar_close['c'] - bar_open['c']
    threshold = ATR_MULT * atr
    if abs(disp) < threshold:
        return {'day': day, 'status': 'no_signal', 'atr': round(atr, 4), 'disp': round(disp, 4),
                'threshold': round(threshold, 4)}

    right = 'C' if disp > 0 else 'P'
    ref_spot = bar_close['c']

    strike, occ, entry_q = probe_strike_for_quote(day, right, ref_spot)
    if strike is None:
        return {'day': day, 'status': 'no_entry_quote', 'atr': round(atr, 4), 'disp': round(disp, 4),
                'threshold': round(threshold, 4), 'right': right, 'ref_spot': ref_spot}

    entry_ask = entry_q['ask']
    if entry_ask < SPX_MIN_COST:
        return {'day': day, 'status': 'below_cost_floor', 'atr': round(atr, 4), 'disp': round(disp, 4),
                'threshold': round(threshold, 4), 'right': right, 'strike': strike, 'entry_ask': entry_ask}

    contracts = max(1, int(TRADE_DOLLARS // (entry_ask * 100)))

    exit_bid, exit_ts, hit_target = poll_exit(occ, day, entry_ask)
    if exit_bid is None:
        return {'day': day, 'status': 'no_exit_quote', 'right': right, 'strike': strike, 'entry_ask': entry_ask}

    pnl_dollar = round((exit_bid - entry_ask) * 100 * contracts, 2)
    return {
        'day': day, 'status': 'traded', 'atr': round(atr, 4), 'disp': round(disp, 4),
        'threshold': round(threshold, 4), 'right': right, 'strike': strike, 'occ': occ,
        'entry_ask': entry_ask, 'contracts': contracts, 'exit_bid': exit_bid, 'exit_time': exit_ts,
        'hit_target': hit_target, 'pnl_dollar': pnl_dollar,
    }


def main():
    results = []
    for day in NOV_DAYS:
        try:
            row = run_day(day)
        except Exception as e:
            row = {'day': day, 'status': 'error', 'error': f'{type(e).__name__}: {e}'}
        results.append(row)
        print(day, row.get('status'),
              (f"pnl=${row['pnl_dollar']:+.2f}" if row.get('status') == 'traded' else row), flush=True)

    with open(Path(__file__).parent / 'mom10_november_trades.json', 'w') as f:
        json.dump(results, f, indent=2)

    traded = [r for r in results if r['status'] == 'traded']
    print(f"\n{len(traded)}/{len(results)} days traded. Sum pnl = ${sum(r['pnl_dollar'] for r in traded):+.2f}")
    for r in results:
        if r['status'] not in ('traded', 'no_signal'):
            print('NON-TRIVIAL SKIP:', r)


if __name__ == '__main__':
    main()
