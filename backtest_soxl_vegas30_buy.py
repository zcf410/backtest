"""
SOXL Vegas Tunnel (EMA12/144/169) breakout entry, buy-side, 20% profit
target -- 30-MINUTE bar variant of backtest_soxl_vegas_buy.py.

The 1-minute version resets its EMA144/169 from scratch every Friday,
which only works because 169 one-minute bars (~2.8h) fit inside a
single RTH session. On 30-minute bars, 169 bars is ~13 TRADING DAYS of
history -- there is no way to warm up the tunnel within one day, so
this variant computes one CONTINUOUS EMA12/144/169 stream across every
weekday (not just Fridays) in the backtest window, carrying state
across day boundaries like a real trend-following indicator would.
Signals are still only acted on when they land on a Friday (SOXL has
no daily 0DTE), using the same breakout rule as the 1m version:
  - 30-min close resampled from 1-min data (RTH 09:30-15:59, last
    1-min close observed in each 30-min window is that bar's close;
    a window with no ticks is skipped, not fabricated).
  - Tunnel = EMA144/EMA169 of that continuous 30-min close series.
    EMA144 > EMA169 = bullish regime, else bearish. First WARMUP_BARS
    (169) bars of the whole history are never trusted as signals
    (~first 13 trading days, 2024-10-18 -> ~2024-11-05).
  - Entry: first 30-min bar on a Friday (<= SIGNAL_CUTOFF) where close
    crosses from at-or-inside the tunnel to outside it, in the
    direction of the prevailing regime -> buy an ATM call/put. Only
    the first qualifying Friday bar is taken per day (one trade/day).
Exit: unchanged from the 1m version -- +20% premium target, or a
30-min tunnel-reversal stop (close re-crosses back through the tunnel
against the position, checked on the same 30-min bars, same day only
since positions are always 0DTE), else 15:45 ET flatten at underlying
intrinsic value. Entry/target/EOD fills still use 1-minute option
data for realistic execution; only the SIGNAL is slower-timeframe.

Reuses the underlying 1-minute bars already cached by
backtest_soxl_vegas_buy.py (/tmp/soxl_spot_cache) for Fridays, and
fetches the missing Monday-Thursday days into the same cache (needed
to build the continuous 30-min series) -- no behavior change to that
cache's format, just more days in it. Also reuses the same sanity
filter validated on TQQQ in backtest_tqqq_vegas_buy.py (drop any
option print above 25% of concurrent spot) for the option leg.

New file only. Run: python3 backtest_soxl_vegas30_buy.py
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

SYMBOL = 'SOXL'
OUT_CSV = Path('trades_soxl_vegas30_buy.csv')
SPOT_CACHE_DIR = Path('/tmp/soxl_spot_cache')
OPT_CACHE_DIR = Path('/tmp/soxl_vegas30_opt_cache')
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
SANE_PRICE_FRAC = 0.25
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_soxl_vegas30_buy.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('soxlvegas30')


def owl_get_bars(symbol_or_occ, day, retries=5):
    token = TOKEN_FILE.read_text().strip()
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    params = {'symbol': symbol_or_occ, 'period': '1m', 'from': day, 'to': tomorrow, 'limit': 5000}
    url = f'{BASE}/api/v1/user/bars?' + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read()).get('bars', [])
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'owl_get_bars failed for {symbol_or_occ} {day}: {last}')


def occ_symbol(day, right, strike):
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:{SYMBOL}{yymmdd}{right}{int(round(strike * 1000)):08d}'


def closes_on_day(bars, day):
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
    f = SPOT_CACHE_DIR / f'{SYMBOL}_{day}.json'
    if f.exists():
        return json.loads(f.read_text())
    bars = owl_get_bars(SYMBOL, day)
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


def sane_opt_map(opt_map, close_map):
    """Drop bars whose premium exceeds a reasonable fraction of the
    concurrent spot -- see backtest_tqqq_vegas_buy.py for the bad-tick
    this guards against (a thin 0DTE print near the full underlying
    price)."""
    out = {}
    for t, p in opt_map.items():
        spot = close_map.get(t)
        if spot is not None and p > SANE_PRICE_FRAC * spot:
            continue
        out[t] = p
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


def all_weekdays(start, end):
    cur = datetime.strptime(start, '%Y-%m-%d').date()
    endd = datetime.strptime(end, '%Y-%m-%d').date()
    out = []
    while cur < endd:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


RTH_LABELS = [f'{(570 + 30 * i) // 60:02d}:{(570 + 30 * i) % 60:02d}' for i in range(13)]  # 09:30 .. 15:30


def resample_30m(close_rows):
    """close_rows: time-sorted (hhmm, close) for one day. Returns
    [(label, close)] for each 30-min RTH window (09:30..15:30) that
    had at least one tick, using the last tick observed in the window."""
    buckets = {}
    for hhmm, c in close_rows:
        if hhmm < '09:30' or hhmm >= '16:00':
            continue
        mins = _mins(hhmm)
        idx = (mins - 570) // 30
        if idx < 0 or idx >= 13:
            continue
        buckets[RTH_LABELS[idx]] = c
    return [(lbl, buckets[lbl]) for lbl in RTH_LABELS if lbl in buckets]


def main():
    weekdays = all_weekdays(START, END)
    fridays = {d for d in weekdays if datetime.strptime(d, '%Y-%m-%d').weekday() == 4}
    log.info(f'{len(weekdays)} weekdays ({len(fridays)} Fridays) to build the continuous 30m tunnel, {START}..{END}.')

    # ---- pass 1: fetch + resample every weekday into one continuous 30m close series ----
    combined = []  # list of (day, label, close)
    day_bars = {}  # day -> [(label, close)], for later per-day reversal lookups
    n_fetch_fail = 0
    for day in weekdays:
        try:
            raw = cached_spot_raw(day)
        except Exception as e:
            log.warning(f'{day}: spot fetch failed, dropped from continuous series: {e}')
            n_fetch_fail += 1
            continue
        close_rows = closes_on_day(raw, day)
        bars30 = resample_30m(close_rows)
        day_bars[day] = bars30
        for lbl, c in bars30:
            combined.append((day, lbl, c))

    log.info(f'continuous series built: {len(combined)} 30m bars across {len(day_bars)} days '
              f'({n_fetch_fail} days dropped on fetch failure).')

    # ---- pass 2: one continuous EMA sweep, recording the first Friday signal per day ----
    a_f = 2.0 / (EMA_FAST + 1)
    a_m = 2.0 / (EMA_MID + 1)
    a_s = 2.0 / (EMA_SLOW + 1)
    ema_f = ema_m = ema_s = combined[0][2]
    prev_close = None
    friday_signal = {}     # day -> (label, side)
    day_tunnel = {}         # day -> {label: (top, bot)}  (for reversal lookups, Fridays only is enough but cheap to keep all)

    for i, (day, lbl, c) in enumerate(combined):
        if i == 0:
            ema_f, ema_m, ema_s = c, c, c
        else:
            ema_f = a_f * c + (1 - a_f) * ema_f
            ema_m = a_m * c + (1 - a_m) * ema_m
            ema_s = a_s * c + (1 - a_s) * ema_s
        bullish = ema_m > ema_s
        top, bot = max(ema_m, ema_s), min(ema_m, ema_s)
        day_tunnel.setdefault(day, {})[lbl] = (top, bot)

        if day in fridays and i >= WARMUP_BARS and lbl <= SIGNAL_CUTOFF and day not in friday_signal:
            if prev_close is not None:
                if bullish and prev_close <= top and c > top:
                    friday_signal[day] = (lbl, 'call')
                elif not bullish and prev_close >= bot and c < bot:
                    friday_signal[day] = (lbl, 'put')
        prev_close = c

    log.info(f'{len(friday_signal)} Fridays produced a Vegas signal (of {len(fridays)}, '
              f'warmup absorbs the first ~{WARMUP_BARS // 13} trading days).')

    # ---- pass 3: for each signal Friday, trade the 0DTE option exactly like the 1m variant ----
    rows_out = []
    n_skip_nosignal = len(fridays) - len(friday_signal)

    for day in sorted(friday_signal):
        sig_t, side = friday_signal[day]
        close_map = dict(day_bars.get(day, []))  # 30m closes only, just for entry_spot fallback
        raw = cached_spot_raw(day)
        full_close_map = close_map_on_day(raw, day)  # 1-min closes, for option ATM pick + EOD flatten

        right = 'C' if side == 'call' else 'P'
        entry_spot = full_close_map.get(sig_t, close_map.get(sig_t))
        try:
            strike, opt_map = find_atm_contract(day, right, entry_spot)
        except Exception as e:
            log.warning(f'{day}: skipping, option fetch failed: {e}')
            continue
        if opt_map:
            opt_map = sane_opt_map(opt_map, full_close_map)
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

        # 30m tunnel-reversal stop: same day, bars strictly after the signal label
        reversal_t = None
        for lbl, (top, bot) in sorted(day_tunnel.get(day, {}).items()):
            if lbl <= sig_t:
                continue
            c = dict(day_bars[day]).get(lbl)
            if c is None:
                continue
            if side == 'call' and c < bot:
                reversal_t = lbl
                break
            if side == 'put' and c > top:
                reversal_t = lbl
                break

        target = entry_price * TARGET_MULT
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
            spot_close = closing_spot(full_close_map)
            if spot_close is not None:
                exit_price = max(0.0, (spot_close - strike) if right == 'C' else (strike - spot_close))
            else:
                exit_price = opt_map[scan_times[-1]] if scan_times else entry_price
            exit_t, exit_reason = EXIT_TIME, 'eod_flatten'

        pnl_dollar = (exit_price - entry_price) * 100 * CONTRACTS
        rows_out.append({'day': day, 'signal_time': sig_t, 'side': side, 'right': right, 'strike': strike,
                          'entry_time': entry_t, 'entry_price': entry_price, 'exit_time': exit_t,
                          'exit_price': exit_price, 'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar})
        log.info(f'{day}: Vegas30 {side} signal @ {sig_t} -> buy {right}{strike} @ {entry_t}={entry_price:.2f}, '
                  f'target={target:.2f} -> {exit_reason} @ {exit_t}={exit_price:.2f} pnl=${pnl_dollar:+.0f}')
        time.sleep(0.05)

    with open(OUT_CSV, 'w', newline='') as f:
        fieldnames = ['day', 'signal_time', 'side', 'right', 'strike', 'entry_time', 'entry_price',
                      'exit_time', 'exit_price', 'exit_reason', 'pnl_dollar']
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows_out)

    n_trades = sum(1 for r in rows_out if r['pnl_dollar'] is not None)
    total_pnl = sum(r['pnl_dollar'] for r in rows_out if r['pnl_dollar'] is not None)
    log.info(f'DONE. {len(fridays)} Fridays: {len(rows_out)} trade attempts ({n_trades} filled, '
              f'total pnl=${total_pnl:+.0f}), {n_skip_nosignal} skipped (no Vegas30 signal by {SIGNAL_CUTOFF}).')


if __name__ == '__main__':
    main()
