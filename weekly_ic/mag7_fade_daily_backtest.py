"""
Range-Fade on Mag7, run EVERY trading day (not just Fridays like
mag7_fade_backtest.py), but always using THAT WEEK's Friday-expiring option
contract -- i.e. Monday trades a 4-DTE option, Tuesday 3-DTE, ..., Friday
0-DTE. Confirmed via OWL probe that a Friday-expiry AAPL contract has real
1-min prints on the Monday of that same week (not just on expiry day itself),
so this is a real, tradeable setup, not just a 0DTE curiosity.

Everything else is identical to mag7_fade_backtest.py's rules (ported from
live/trade_fade.py): 09:30-11:00 ET range, 10-min early-breakout skip, entry
1min after breakout, anchor=0/width=1%-of-spot credit vertical (1 contract),
zero-out or 15:45 ET EOD-flatten exit -- the position is still opened AND
closed same day, same as the whole project's no-overnight-hold convention.
Only the option's DTE changes depending on which weekday it is; the exit
logic doesn't change, so Monday/Tuesday/Wednesday trades will usually exit
via EOD-flatten rather than full decay (far more extrinsic value left with
3-4 days still to expiry) -- that's expected, not a bug.
"""
import sys, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, 'live')
import trade_fade as tf
import pandas as pd

MAG7 = ['AAPL', 'MSFT', 'GOOGL', 'AMZN', 'META', 'NVDA', 'TSLA']
# Daily (not Friday-only) means 5x the tasks of mag7_fade_backtest.py's 1-year
# run, which already took a long while given OWL's erratic latency today.
# Scoped to the most recent ~3 months to get a timely result; widen later
# once OWL recovers or if the user wants more sample.
START = dt.date(2026, 8, 1)
END = dt.date(2026, 11, 13)
RANGE_START = dt.time(9, 30)
RANGE_END = dt.time(11, 0)
MIN_DELAY_MIN = 10
EOD_FLATTEN = dt.time(15, 45)
ZERO_OUT_THRESH = 0.005

NY_bars_cache = {}

def fetch_day_bars(symbol, day, retries=1):
    """No-retry, short-timeout fetch -- see mag7_fade_backtest.py for why."""
    key = (symbol, day)
    if key in NY_bars_cache:
        return NY_bars_cache[key]
    d = None
    for attempt in range(retries):
        try:
            d = tf.owl_get_bars(symbol, period='1m', limit=5000, from_=str(day), to=str(day + dt.timedelta(days=1)), timeout=6)
            break
        except Exception:
            pass
    if d is None:
        NY_bars_cache[key] = []
        return []
    seen = {}
    for b in d.get('bars', []):
        t_utc = dt.datetime.utcfromtimestamp(b['t']/1000).replace(tzinfo=dt.timezone.utc)
        t_ny = t_utc.astimezone(tf.NY)
        if t_ny.date() != day:
            continue
        minute = t_ny.replace(second=0, microsecond=0)
        seen[minute] = {'t': minute, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c']}
    out = sorted(seen.values(), key=lambda b: b['t'])
    NY_bars_cache[key] = out
    return out

def occ(symbol, expiry_day, right, strike):
    yymmdd = expiry_day.strftime('%y%m%d')
    return f'O:{symbol}{yymmdd}{right}{int(round(strike*1000)):08d}'

def week_friday(day):
    return day + dt.timedelta(days=4 - day.weekday())

def candidate_increments(spot):
    if spot < 30: return [1, 2.5, 5]
    if spot < 100: return [2.5, 5, 1, 10]
    if spot < 300: return [5, 2.5, 10, 1]
    return [5, 10, 2.5, 20]

def find_real_leg(symbol, trading_day, expiry_day, right, target):
    """Probe nearby strikes for a real listed+traded contract closest to
    target, fetching that TRADING DAY's bars for the given expiry's symbol."""
    incs = candidate_increments(target)
    tried = set()
    candidates = []
    for inc in incs:
        base = round(target / inc) * inc
        for mult in (0, -1, 1):
            k = round(base + mult * inc, 2)
            if k not in tried:
                tried.add(k)
                candidates.append((abs(k - target), k))
    candidates.sort()
    for _, k in candidates:
        bars = fetch_day_bars(occ(symbol, expiry_day, right, k), trading_day)
        if bars:
            return k, bars
    return None, None

def bar_at_or_after(bars, t):
    for b in bars:
        if b['t'].time() >= t:
            return b
    return None

def all_weekdays(start, end):
    d = start
    out = []
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out

def process_one(symbol, trading_day):
    """Returns (trade_dict_or_None, skip_reason_or_None)."""
    expiry_day = week_friday(trading_day)
    dte = (expiry_day - trading_day).days

    bars = fetch_day_bars(symbol, trading_day)
    if not bars:
        return None, 'no_underlying'
    range_bars = [b for b in bars if RANGE_START <= b['t'].time() < RANGE_END]
    if len(range_bars) < 60:
        return None, 'range_incomplete'
    range_hi = max(b['h'] for b in range_bars)
    range_lo = min(b['l'] for b in range_bars)

    scan_bars = [b for b in bars if b['t'].time() >= RANGE_END]
    breakout_side, breakout_time, breakout_bar = None, None, None
    for b in scan_bars:
        if b['c'] > range_hi:
            breakout_side, breakout_time, breakout_bar = 'high', b['t'], b
        elif b['c'] < range_lo:
            breakout_side, breakout_time, breakout_bar = 'low', b['t'], b
        else:
            continue
        break
    if breakout_time is None:
        return None, 'no_breakout'
    minutes_from_1100 = (breakout_time.hour * 60 + breakout_time.minute) - 11 * 60
    if minutes_from_1100 <= MIN_DELAY_MIN:
        return None, 'early_breakout'

    spot = breakout_bar['c']
    if breakout_side == 'high':
        right = 'P'
        short_target = range_lo
    else:
        right = 'C'
        short_target = range_hi

    width_target = max(5, round(spot * 0.01))
    short_strike, short_bars = find_real_leg(symbol, trading_day, expiry_day, right, short_target)
    if short_strike is None:
        return None, 'no_strike'
    if right == 'P':
        long_strike, long_bars = find_real_leg(symbol, trading_day, expiry_day, right, short_strike - width_target)
    else:
        long_strike, long_bars = find_real_leg(symbol, trading_day, expiry_day, right, short_strike + width_target)
    if long_strike is None or long_strike == short_strike:
        return None, 'no_strike'

    entry_trigger = (breakout_time + dt.timedelta(minutes=1)).time()
    short_entry_bar = bar_at_or_after(short_bars, entry_trigger)
    long_entry_bar = bar_at_or_after(long_bars, entry_trigger)
    if short_entry_bar is None or long_entry_bar is None:
        return None, 'no_strike'
    net_credit = short_entry_bar['c'] - long_entry_bar['c']
    if net_credit <= 0:
        return None, 'non_positive_credit'

    exit_cost, reason = None, None
    entry_dt_time = short_entry_bar['t'].time()
    for sb in short_bars:
        if sb['t'].time() <= entry_dt_time:
            continue
        lb = next((x for x in long_bars if x['t'] == sb['t']), None)
        if lb is None:
            continue
        cost = sb['c'] - lb['c']
        if cost <= ZERO_OUT_THRESH:
            exit_cost, reason = cost, 'zeroed_out'
            break
        if sb['t'].time() >= EOD_FLATTEN:
            exit_cost, reason = cost, 'eod_flatten'
            break
    if exit_cost is None:
        if len(short_bars) and len(long_bars):
            exit_cost, reason = short_bars[-1]['c'] - long_bars[-1]['c'], 'eod_flatten_lastbar'
        else:
            return None, 'no_exit_bars'

    pnl_dollar = round((net_credit - exit_cost) * 100, 2)
    trade = {
        'symbol': symbol, 'day': str(trading_day), 'expiry': str(expiry_day), 'dte': dte,
        'spot': spot, 'side': breakout_side, 'right': right,
        'range_hi': range_hi, 'range_lo': range_lo, 'breakout_time': str(breakout_time.time()),
        'short_strike': short_strike, 'long_strike': long_strike,
        'net_credit': net_credit, 'exit_cost': exit_cost, 'exit_reason': reason,
        'pnl_dollar': pnl_dollar,
    }
    return trade, None

if __name__ == '__main__':
    days = all_weekdays(START, END)
    print(f'{len(days)} trading days in range {START}..{END}, {len(MAG7)} symbols, {len(days)*len(MAG7)} tasks', flush=True)
    tasks = [(sym, day) for sym in MAG7 for day in days]
    results = {sym: {'trades': [], 'skipped': {}} for sym in MAG7}

    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(process_one, sym, day): (sym, day) for sym, day in tasks}
        for fut in as_completed(futs):
            sym, day = futs[fut]
            try:
                trade, skip_reason = fut.result()
            except Exception as e:
                trade, skip_reason = None, f'error:{e}'
            if trade:
                results[sym]['trades'].append(trade)
            elif skip_reason:
                results[sym]['skipped'][skip_reason] = results[sym]['skipped'].get(skip_reason, 0) + 1
            done += 1
            if done % 50 == 0:
                print(f'  ...{done}/{len(tasks)} tasks done ({time.time()-t0:.0f}s)', flush=True)

    all_trades = []
    for sym in MAG7:
        trades = results[sym]['trades']
        skipped = results[sym]['skipped']
        all_trades.extend(trades)
        df = pd.DataFrame(trades)
        n = len(df)
        if n:
            win = (df.pnl_dollar > 0).mean() * 100
            print(f'{sym}: n={n} win={win:.1f}% sum=${df.pnl_dollar.sum():+.0f} avg=${df.pnl_dollar.mean():+.0f} '
                  f'worst=${df.pnl_dollar.min():.0f} best=${df.pnl_dollar.max():.0f}  skipped={skipped}', flush=True)
        else:
            print(f'{sym}: NO TRADES  skipped={skipped}', flush=True)

    out = pd.DataFrame(all_trades)
    out.to_csv('weekly_ic/mag7_fade_daily_trades.csv', index=False)
    print(f'\nTotal trades: {len(out)}  ({time.time()-t0:.0f}s total)  -> weekly_ic/mag7_fade_daily_trades.csv', flush=True)
