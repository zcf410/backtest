"""
SOXL opening-range breakout + CCI(14) pullback entry timing, buy-side,
20% profit target.

Same Friday-only (SOXL has no daily 0DTE) opening-range breakout as
backtest_soxl_fade_buy.py -- but instead of buying immediately at
breakout, this waits for a 1-minute CCI(14) signal that times a pullback
WITHIN the breakout direction before entering:
  - broke the range HIGH (bullish breakout) -> wait for CCI(14) to go
    oversold (<-100), i.e. a short dip inside the uptrend -> buy an ATM call
  - broke the range LOW (bearish breakout) -> wait for CCI(14) to go
    overbought (>+100), i.e. a short bounce inside the downtrend -> buy an
    ATM put
If CCI never reaches that zone by a 15:30 ET cutoff, skip the day (same
"give up" convention as every other variant here). Exit: close at a +20%
gain on the premium paid, else flatten at 15:45 ET (priced via underlying
intrinsic value -- same fix validated in backtest_fade_stoploss.py).

Reuses the underlying bars already cached by backtest_soxl_fade_buy.py
(/tmp/soxl_spot_cache, full OHLC) for the CCI calculation -- no new
underlying fetches needed, only new option-leg fetches for the
(different) CCI-timed entry points.

CCI(14): typical price TP = (H+L+C)/3; CCI = (TP - SMA14(TP)) /
(0.015 * mean_abs_deviation14(TP)). Computed on 1-min RTH bars starting
09:30 ET (same window the opening range itself starts from), so the
first valid CCI reading is at bar #14 (~09:44).

New files only. Run: python3 backtest_soxl_cci_buy.py
"""
import json
import time
import urllib.request
import urllib.parse
import csv
import logging
import sys
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

OUT_CSV = Path('trades_soxl_cci_buy.csv')
SPOT_CACHE_DIR = Path('/tmp/soxl_spot_cache')
OPT_CACHE_DIR = Path('/tmp/soxl_cci_opt_cache')
TOKEN_FILE = Path('live/owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
STRIKE_INCR = 1.0
START = '2024-10-18'
END = '2026-11-21'
RANGE_END = '11:00'
EARLY_BREAKOUT_CUTOFF = '11:10'
CCI_PERIOD = 14
CCI_OVERSOLD = -100.0
CCI_OVERBOUGHT = 100.0
SIGNAL_CUTOFF = '15:30'
EXIT_TIME = '15:45'
TARGET_MULT = 1.20
CONTRACTS = 1
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_soxl_cci_buy.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('soxlcci')


def owl_get_bars(symbol_or_occ, day, retries=5):
    token = TOKEN_FILE.read_text().strip()
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    params = {'symbol': symbol_or_occ, 'period': '1m', 'from': day, 'to': tomorrow, 'limit': 5000}
    url = f'{BASE}/api/v1/user/bars?' + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read()).get('bars', [])
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'owl_get_bars failed for {symbol_or_occ} {day}: {last}')


def occ_symbol(day, right, strike):
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:SOXL{yymmdd}{right}{int(round(strike * 1000)):08d}'


def ohlc_on_day(bars, day):
    """Full OHLC per minute (not just close) -- needed for CCI's typical
    price. Returns a time-sorted list of (hhmm, h, l, c)."""
    rows = []
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        rows.append((d.strftime('%H:%M'), b['h'], b['l'], b['c']))
    rows.sort(key=lambda r: r[0])
    return rows


def close_map_on_day(bars, day):
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def cached_spot_raw(day):
    SPOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    f = SPOT_CACHE_DIR / f'SOXL_{day}.json'
    if f.exists():
        return json.loads(f.read_text())
    bars = owl_get_bars('SOXL', day)
    f.write_text(json.dumps(bars))
    return bars


def cached_option(day, right, strike):
    OPT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = f'{day}_{right}_{strike}'.replace('.', 'p')
    f = OPT_CACHE_DIR / f'{key}.json'
    if f.exists():
        bars = json.loads(f.read_text())
    else:
        bars = owl_get_bars(occ_symbol(day, right, strike), day)
        f.write_text(json.dumps(bars))
    return close_map_on_day(bars, day)


def find_atm_contract(day, right, spot):
    base = round(spot / STRIKE_INCR) * STRIKE_INCR
    for offset in [0, -1, 1, -2, 2, -3, 3]:
        strike = base + offset * STRIKE_INCR
        by_minute = cached_option(day, right, strike)
        if by_minute:
            return strike, by_minute
    return None, None


def compute_cci(rows, period=CCI_PERIOD):
    """rows: time-sorted (hhmm, h, l, c). Returns {hhmm: cci} for every bar
    from index `period-1` onward (needs `period` bars of history)."""
    tp = [(h + l + c) / 3.0 for _, h, l, c in rows]
    out = {}
    for i in range(period - 1, len(rows)):
        window = tp[i - period + 1:i + 1]
        sma = sum(window) / period
        mad = sum(abs(x - sma) for x in window) / period
        if mad == 0:
            continue
        cci = (tp[i] - sma) / (0.015 * mad)
        out[rows[i][0]] = cci
    return out


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def price_at_or_after(by_minute, hhmm):
    for t in sorted(by_minute):
        if t >= hhmm:
            return by_minute[t], t
    return None, None


def closing_spot(close_map):
    candidates = [t for t in close_map if '15:20' <= t <= '16:10']
    if candidates:
        t = min(candidates, key=lambda tt: abs(_mins(tt) - _mins(EXIT_TIME)))
    elif close_map:
        t = max(close_map)
    else:
        return None
    return close_map[t]


def all_fridays(start, end):
    cur = datetime.strptime(start, '%Y-%m-%d').date()
    endd = datetime.strptime(end, '%Y-%m-%d').date()
    cur += timedelta(days=(4 - cur.weekday()) % 7)
    out = []
    while cur < endd:
        out.append(cur.isoformat())
        cur += timedelta(days=7)
    return out


def main():
    fridays = all_fridays(START, END)
    log.info(f'{len(fridays)} Fridays to test, {START}..{END}.')

    rows_out = []
    n_skip_norange, n_skip_early, n_skip_nobreak, n_skip_nosignal = 0, 0, 0, 0

    for day in fridays:
        raw = cached_spot_raw(day)
        ohlc = ohlc_on_day(raw, day)
        close_map = {h: c for h, hi, lo, c in ohlc}

        rth_rows = [r for r in ohlc if '09:30' <= r[0]]
        range_rows = [r for r in rth_rows if r[0] <= RANGE_END]
        if len(range_rows) < 60:
            n_skip_norange += 1
            continue
        range_hi = max(r[1] for r in range_rows)
        range_lo = min(r[2] for r in range_rows)

        post_range = [r for r in rth_rows if r[0] > RANGE_END]
        breakout_t, breakout_side = None, None
        for h, hi, lo, c in post_range:
            if c > range_hi:
                breakout_t, breakout_side = h, 'high'
                break
            if c < range_lo:
                breakout_t, breakout_side = h, 'low'
                break
        if breakout_t is None:
            n_skip_nobreak += 1
            continue
        if breakout_t <= EARLY_BREAKOUT_CUTOFF:
            n_skip_early += 1
            continue

        cci_map = compute_cci(rth_rows)
        signal_times = sorted(t for t in cci_map if breakout_t <= t <= SIGNAL_CUTOFF)
        sig_t, sig_cci = None, None
        want_oversold = (breakout_side == 'high')
        for t in signal_times:
            v = cci_map[t]
            if want_oversold and v <= CCI_OVERSOLD:
                sig_t, sig_cci = t, v
                break
            if not want_oversold and v >= CCI_OVERBOUGHT:
                sig_t, sig_cci = t, v
                break

        if sig_t is None:
            n_skip_nosignal += 1
            continue

        right = 'C' if breakout_side == 'high' else 'P'
        entry_spot = close_map.get(sig_t)
        strike, opt_map = find_atm_contract(day, right, entry_spot)
        if strike is None:
            rows_out.append({'day': day, 'breakout_side': breakout_side, 'breakout_time': breakout_t,
                              'signal_time': sig_t, 'signal_cci': sig_cci, 'right': right, 'strike': None,
                              'entry_time': None, 'entry_price': None, 'exit_time': None, 'exit_price': None,
                              'exit_reason': 'no_contract', 'pnl_dollar': None})
            continue

        entry_price, entry_t = price_at_or_after(opt_map, sig_t)
        if entry_price is None:
            rows_out.append({'day': day, 'breakout_side': breakout_side, 'breakout_time': breakout_t,
                              'signal_time': sig_t, 'signal_cci': sig_cci, 'right': right, 'strike': strike,
                              'entry_time': None, 'entry_price': None, 'exit_time': None, 'exit_price': None,
                              'exit_reason': 'no_entry_price', 'pnl_dollar': None})
            continue

        target = entry_price * TARGET_MULT
        scan_times = sorted(t for t in opt_map if entry_t <= t <= EXIT_TIME)
        exit_t, exit_price, exit_reason = None, None, None
        for t in scan_times:
            if opt_map[t] >= target:
                exit_t, exit_price, exit_reason = t, opt_map[t], 'target_hit'
                break

        if exit_t is None:
            spot_close = closing_spot(close_map)
            if spot_close is not None:
                exit_price = max(0.0, (spot_close - strike) if right == 'C' else (strike - spot_close))
            else:
                exit_price = opt_map[scan_times[-1]] if scan_times else entry_price
            exit_t, exit_reason = EXIT_TIME, 'eod_flatten'

        pnl_dollar = (exit_price - entry_price) * 100 * CONTRACTS
        rows_out.append({'day': day, 'breakout_side': breakout_side, 'breakout_time': breakout_t,
                          'signal_time': sig_t, 'signal_cci': round(sig_cci, 1), 'right': right, 'strike': strike,
                          'entry_time': entry_t, 'entry_price': entry_price, 'exit_time': exit_t,
                          'exit_price': exit_price, 'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar})
        log.info(f'{day}: broke {breakout_side} @ {breakout_t}, CCI signal @ {sig_t} ({sig_cci:.0f}) -> '
                  f'buy {right}{strike} @ {entry_t}={entry_price:.2f}, target={target:.2f} -> {exit_reason} @ '
                  f'{exit_t}={exit_price:.2f} pnl=${pnl_dollar:+.0f}')
        time.sleep(0.1)

    with open(OUT_CSV, 'w', newline='') as f:
        fieldnames = ['day', 'breakout_side', 'breakout_time', 'signal_time', 'signal_cci', 'right', 'strike',
                      'entry_time', 'entry_price', 'exit_time', 'exit_price', 'exit_reason', 'pnl_dollar']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows_out)

    log.info(f'DONE. {len(fridays)} Fridays: {len(rows_out)} trade attempts, '
             f'{n_skip_norange} skipped (no range data), {n_skip_early} skipped (early breakout), '
             f'{n_skip_nobreak} skipped (no breakout), {n_skip_nosignal} skipped (no CCI signal by {SIGNAL_CUTOFF}).')


if __name__ == '__main__':
    main()
