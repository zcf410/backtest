"""
SOXL Vegas Tunnel (EMA12/144/169) breakout entry, buy-side, 20% profit
target.

Same Friday-only (SOXL has no daily 0DTE) 1-minute-bar architecture as
backtest_soxl_cci_buy.py, but the entry timing signal is the classic
"Vegas Tunnel" instead of CCI:
  - Tunnel = EMA144 and EMA169 of 1-min close, seeded from the first RTH
    bar and warmed up for 169 bars (~09:30 -> ~12:19 ET) before any
    signal is trusted.
  - Trend regime: EMA144 > EMA169 = bullish regime, EMA144 < EMA169 =
    bearish regime.
  - Entry signal: first minute (after warmup, before SIGNAL_CUTOFF)
    where close crosses from at-or-below the tunnel top to above it
    while the regime is bullish -> buy an ATM call; symmetric cross
    from at-or-above the tunnel bottom to below it while the regime is
    bearish -> buy an ATM put. Only the first qualifying cross of the
    day is taken (one trade/day, same convention as every other
    variant here).
Exit: close at a +20% gain on the premium paid; or if the tunnel
breakout reverses (close re-crosses back through the tunnel against
the position -- the trend that justified the trade no longer holds),
exit at that bar's intrinsic-equivalent option price; else flatten at
15:45 ET (priced via underlying intrinsic value, same fix validated in
backtest_fade_stoploss.py).

Reuses the underlying bars already cached by backtest_soxl_fade_buy.py
(/tmp/soxl_spot_cache, full OHLC) -- no new underlying fetches needed,
only new option-leg fetches for the (different) Vegas-timed entries.

New file only. Run: python3 backtest_soxl_vegas_buy.py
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

OUT_CSV = Path('trades_soxl_vegas_buy.csv')
SPOT_CACHE_DIR = Path('/tmp/soxl_spot_cache')
OPT_CACHE_DIR = Path('/tmp/soxl_vegas_opt_cache')
TOKEN_FILE = Path('live/owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
STRIKE_INCR = 1.0
START = '2024-10-18'
END = '2026-11-27'
EMA_FAST = 12
EMA_MID = 144
EMA_SLOW = 169
WARMUP_BARS = EMA_SLOW
SIGNAL_CUTOFF = '15:30'
EXIT_TIME = '15:45'
TARGET_MULT = 1.20
CONTRACTS = 1
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_soxl_vegas_buy.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('soxlvegas')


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


def closes_on_day(bars, day):
    """Time-sorted (hhmm, close) for one day."""
    rows = []
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        rows.append((d.strftime('%H:%M'), b['c']))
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


SANE_PRICE_FRAC = 0.25


def sane_opt_map(opt_map, close_map):
    """Drop bars whose premium exceeds a reasonable fraction of the
    concurrent spot -- thin 0DTE chains occasionally carry a
    stale/crossed print (confirmed in the TQQQ variant of this script:
    a nominal ATM call printing near the full underlying price on
    volume 1) that would otherwise masquerade as a real fill."""
    out = {}
    for t, p in opt_map.items():
        spot = close_map.get(t)
        if spot is not None and p > SANE_PRICE_FRAC * spot:
            continue
        out[t] = p
    return out


def compute_vegas_tunnel(rows):
    """rows: time-sorted (hhmm, close). Returns time-sorted list of
    (hhmm, close, ema144, ema169, bullish_regime) starting from the
    first bar (EMAs seeded on bar 0, so early readings are unstable --
    callers must respect WARMUP_BARS before trusting a signal)."""
    out = []
    ema_f = ema_m = ema_s = rows[0][1]
    a_f = 2.0 / (EMA_FAST + 1)
    a_m = 2.0 / (EMA_MID + 1)
    a_s = 2.0 / (EMA_SLOW + 1)
    for i, (hhmm, c) in enumerate(rows):
        if i == 0:
            ema_f, ema_m, ema_s = c, c, c
        else:
            ema_f = a_f * c + (1 - a_f) * ema_f
            ema_m = a_m * c + (1 - a_m) * ema_m
            ema_s = a_s * c + (1 - a_s) * ema_s
        out.append((hhmm, c, ema_m, ema_s, ema_m > ema_s))
    return out


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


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


def find_signal(tunnel):
    """First qualifying tunnel breakout at or after WARMUP_BARS and at
    or before SIGNAL_CUTOFF. Returns (hhmm, side) or (None, None)."""
    prev_close = None
    for i, (hhmm, c, ema_m, ema_s, bullish) in enumerate(tunnel):
        if i < WARMUP_BARS or hhmm > SIGNAL_CUTOFF:
            prev_close = c
            continue
        top, bot = max(ema_m, ema_s), min(ema_m, ema_s)
        if bullish and prev_close is not None and prev_close <= top and c > top:
            return hhmm, 'call'
        if not bullish and prev_close is not None and prev_close >= bot and c < bot:
            return hhmm, 'put'
        prev_close = c
    return None, None


def find_reversal_exit(tunnel, side, entry_t):
    """First bar after entry_t where close re-crosses back through the
    tunnel against `side`. Returns hhmm or None."""
    for hhmm, c, ema_m, ema_s, _bullish in tunnel:
        if hhmm <= entry_t:
            continue
        top, bot = max(ema_m, ema_s), min(ema_m, ema_s)
        if side == 'call' and c < bot:
            return hhmm
        if side == 'put' and c > top:
            return hhmm
    return None


def main():
    fridays = all_fridays(START, END)
    log.info(f'{len(fridays)} Fridays to test, {START}..{END}.')

    rows_out = []
    n_skip_nodata, n_skip_nosignal = 0, 0

    for day in fridays:
        raw = cached_spot_raw(day)
        close_rows = [r for r in closes_on_day(raw, day) if r[0] >= '09:30']
        close_map = dict(close_rows)
        if len(close_rows) < WARMUP_BARS + 1:
            n_skip_nodata += 1
            continue

        tunnel = compute_vegas_tunnel(close_rows)
        sig_t, side = find_signal(tunnel)
        if sig_t is None:
            n_skip_nosignal += 1
            continue

        right = 'C' if side == 'call' else 'P'
        entry_spot = close_map.get(sig_t)
        strike, opt_map = find_atm_contract(day, right, entry_spot)
        if opt_map:
            opt_map = sane_opt_map(opt_map, close_map)
        if strike is None:
            rows_out.append({'day': day, 'signal_time': sig_t, 'side': side, 'right': right, 'strike': None,
                              'entry_time': None, 'entry_price': None, 'exit_time': None, 'exit_price': None,
                              'exit_reason': 'no_contract', 'pnl_dollar': None})
            continue

        entry_t = min((t for t in opt_map if t >= sig_t), default=None)
        if entry_t is None:
            rows_out.append({'day': day, 'signal_time': sig_t, 'side': side, 'right': right, 'strike': strike,
                              'entry_time': None, 'entry_price': None, 'exit_time': None, 'exit_price': None,
                              'exit_reason': 'no_entry_price', 'pnl_dollar': None})
            continue
        entry_price = opt_map[entry_t]

        target = entry_price * TARGET_MULT
        reversal_t = find_reversal_exit(tunnel, side, sig_t)
        scan_times = sorted(t for t in opt_map if entry_t <= t <= EXIT_TIME)
        exit_t, exit_price, exit_reason = None, None, None
        for t in scan_times:
            if opt_map[t] >= target:
                exit_t, exit_price, exit_reason = t, opt_map[t], 'target_hit'
                break
            if reversal_t is not None and t >= reversal_t:
                exit_t, exit_price, exit_reason = t, opt_map[t], 'tunnel_reversal'
                break

        if exit_t is None:
            spot_close = closing_spot(close_map)
            if spot_close is not None:
                exit_price = max(0.0, (spot_close - strike) if right == 'C' else (strike - spot_close))
            else:
                exit_price = opt_map[scan_times[-1]] if scan_times else entry_price
            exit_t, exit_reason = EXIT_TIME, 'eod_flatten'

        pnl_dollar = (exit_price - entry_price) * 100 * CONTRACTS
        rows_out.append({'day': day, 'signal_time': sig_t, 'side': side, 'right': right, 'strike': strike,
                          'entry_time': entry_t, 'entry_price': entry_price, 'exit_time': exit_t,
                          'exit_price': exit_price, 'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar})
        log.info(f'{day}: Vegas {side} signal @ {sig_t} -> buy {right}{strike} @ {entry_t}={entry_price:.2f}, '
                  f'target={target:.2f} -> {exit_reason} @ {exit_t}={exit_price:.2f} pnl=${pnl_dollar:+.0f}')
        time.sleep(0.1)

    with open(OUT_CSV, 'w', newline='') as f:
        fieldnames = ['day', 'signal_time', 'side', 'right', 'strike', 'entry_time', 'entry_price',
                      'exit_time', 'exit_price', 'exit_reason', 'pnl_dollar']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows_out)

    n_trades = sum(1 for r in rows_out if r['pnl_dollar'] is not None)
    total_pnl = sum(r['pnl_dollar'] for r in rows_out if r['pnl_dollar'] is not None)
    log.info(f'DONE. {len(fridays)} Fridays: {len(rows_out)} trade attempts ({n_trades} filled, '
              f'total pnl=${total_pnl:+.0f}), {n_skip_nodata} skipped (no data), '
              f'{n_skip_nosignal} skipped (no Vegas signal by {SIGNAL_CUTOFF}).')


if __name__ == '__main__':
    main()
