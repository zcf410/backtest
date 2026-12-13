"""
Range-Fade applied to Mag7 single names (AAPL, MSFT, GOOGL, AMZN, META, NVDA, TSLA).

IMPORTANT STRUCTURAL DIFFERENCE from the SPX/QQQ version: SPX and QQQ both
list options expiring EVERY trading day, so "0DTE" happens daily. Confirmed
via OWL probe that Mag7 single names do NOT -- e.g. O:AAPL261110* (a Tuesday)
has zero data, while O:AAPL261113* (that week's Friday) has real prints.
Single-name weeklies here only expire Friday. So this test is FRIDAY-ONLY:
same intraday rules (09:30-11:00 range, 10-min early-breakout skip, entry
1min after breakout, anchor/width credit vertical, zero-out or EOD-flatten
exit), just run once a week per name instead of daily.

Rules ported 1:1 from live/trade_fade.py (update_range_and_breakout,
try_enter, _flatten_check):
  Range:    09:30-11:00 ET high/low of 1-min bars.
  Breakout: first 1-min bar CLOSE beyond either edge, scanning from 11:00.
            If within 10 min of 11:00 -> skip the whole symbol for the week.
  Entry:    1 min after the breakout bar's close price (same-minute lookup).
            broke high -> sell put spread anchored below range_lo
            broke low  -> sell call spread anchored above range_hi
  Anchor:   0 (QQQ convention -- sell right at the untouched edge; SPX's +10
            anchor was tuned specifically for SPX's own point scale, doesn't
            port meaningfully to single names).
  Width:    no IBKR chain access in this standalone script, so strikes are
            discovered empirically: probe OWL for real listed contracts near
            (anchor_target) and (anchor_target +/- width_target), width_target
            = max(5, round(spot*0.01)). First probe that returns real OWL
            prints wins -- this just finds *a* real strike near our target,
            same spirit as nearest_strike() against the live IBKR chain.
  Sizing:   1 contract/trade, uniform across all 7 names (no calibrated
            per-name sizing exists, unlike SPX 3x/QQQ 6x).
  Exit:     buy back when cost_to_close <= $0.005 (full decay), else flatten
            at 15:45 ET using whatever cost_to_close is at/just-before then.
  Pricing:  OWL LAST-TRADE 1-min bar closes on both legs (same convention as
            the whole project -- no real bid/ask, so real fills would be worse).
"""
import sys, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, 'live')
import trade_fade as tf
import pandas as pd

MAG7 = ['AAPL', 'MSFT', 'GOOGL', 'AMZN', 'META', 'NVDA', 'TSLA']
END = dt.date(2026, 11, 13)
START = END - dt.timedelta(days=365 * 2)
RANGE_START = dt.time(9, 30)
RANGE_END = dt.time(11, 0)
MIN_DELAY_MIN = 10
EOD_FLATTEN = dt.time(15, 45)
ZERO_OUT_THRESH = 0.005

NY_bars_cache = {}

def fetch_day_bars(symbol, day, retries=1):
    """No-retry, short-timeout fetch: a slow/failing call just counts as 'no
    data' for that one candidate rather than blocking a worker thread for a
    long retry chain -- OWL's latency today is highly variable (seen 0.3s to
    15s across this session), so bounding worst-case per-call time matters
    more than squeezing out every last legitimately-slow-but-real response."""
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
    out = []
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

def occ(symbol, day, right, strike):
    yymmdd = day.strftime('%y%m%d')
    return f'O:{symbol}{yymmdd}{right}{int(round(strike*1000)):08d}'

def candidate_increments(spot):
    if spot < 30: return [1, 2.5, 5]
    if spot < 100: return [2.5, 5, 1, 10]
    if spot < 300: return [5, 2.5, 10, 1]
    return [5, 10, 2.5, 20]

def find_real_leg(symbol, day, right, target):
    """Probe nearby strikes (by increment) for a real listed+traded contract
    closest to target. Returns (strike, day_bars) or (None, None)."""
    incs = candidate_increments(target)
    tried = set()
    candidates = []
    for inc in incs:
        base = round(target / inc) * inc
        for mult in (0, -1, 1):
            k = base + mult * inc
            k = round(k, 2)
            if k not in tried:
                tried.add(k)
                candidates.append((abs(k - target), k))
    candidates.sort()
    for _, k in candidates:
        bars = fetch_day_bars(occ(symbol, day, right, k), day)
        if bars:
            return k, bars
    return None, None

def bar_at_or_after(bars, t):
    for b in bars:
        if b['t'].time() >= t:
            return b
    return None

def all_fridays(start, end):
    d = start
    while d.weekday() != 4:
        d += dt.timedelta(days=1)
    out = []
    while d <= end:
        out.append(d)
        d += dt.timedelta(days=7)
    return out

def process_one(symbol, day):
    """Returns (trade_dict_or_None, skip_reason_or_None)."""
    bars = fetch_day_bars(symbol, day)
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
    short_strike, short_bars = find_real_leg(symbol, day, right, short_target)
    if short_strike is None:
        return None, 'no_strike'
    if right == 'P':
        long_strike, long_bars = find_real_leg(symbol, day, right, short_strike - width_target)
    else:
        long_strike, long_bars = find_real_leg(symbol, day, right, short_strike + width_target)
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
        'symbol': symbol, 'day': str(day), 'spot': spot, 'side': breakout_side, 'right': right,
        'range_hi': range_hi, 'range_lo': range_lo, 'breakout_time': str(breakout_time.time()),
        'short_strike': short_strike, 'long_strike': long_strike,
        'net_credit': net_credit, 'exit_cost': exit_cost, 'exit_reason': reason,
        'pnl_dollar': pnl_dollar,
    }
    return trade, None

if __name__ == '__main__':
    fridays = all_fridays(START, END)
    print(f'{len(fridays)} Fridays in range {START}..{END}, {len(MAG7)} symbols, {len(fridays)*len(MAG7)} tasks', flush=True)
    tasks = [(sym, day) for sym in MAG7 for day in fridays]
    results = {}  # symbol -> {'trades': [...], 'skipped': {...}}
    for sym in MAG7:
        results[sym] = {'trades': [], 'skipped': {}}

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
            if done % 20 == 0:
                print(f'  ...{done}/{len(tasks)} tasks done ({time.time()-t0:.0f}s)', flush=True)

    years = (END - START).days / 365.25
    all_trades = []
    for sym in MAG7:
        trades = results[sym]['trades']
        skipped = results[sym]['skipped']
        all_trades.extend(trades)
        df = pd.DataFrame(trades)
        n = len(df)
        if n:
            df = df.sort_values('day').reset_index(drop=True)
            win = (df.pnl_dollar > 0).mean() * 100
            cum = df.pnl_dollar.cumsum()
            max_dd = (cum - cum.cummax()).min()
            # capital-at-risk proxy: max loss on a single spread = (width - credit) * 100
            # (standard broker margin for a credit vertical); use the worst width seen
            # for this symbol as the "required capital" denominator for annualized return.
            width_per_trade = (df.long_strike - df.short_strike).abs()
            required_capital = (width_per_trade * 100 - df.net_credit * 100).max()
            annualized_pct = (df.pnl_dollar.sum() / required_capital) / years * 100 if required_capital else float('nan')
            print(f'{sym}: n={n} win={win:.1f}% sum=${df.pnl_dollar.sum():+.0f} avg=${df.pnl_dollar.mean():+.0f} '
                  f'worst=${df.pnl_dollar.min():.0f} best=${df.pnl_dollar.max():.0f} max_dd=${max_dd:.0f} '
                  f'ann_return={annualized_pct:+.1f}%  skipped={skipped}', flush=True)
        else:
            print(f'{sym}: NO TRADES  skipped={skipped}', flush=True)

    out = pd.DataFrame(all_trades)
    out.to_csv('weekly_ic/mag7_fade_trades.csv', index=False)
    print(f'\nTotal trades: {len(out)}  ({time.time()-t0:.0f}s total)  -> weekly_ic/mag7_fade_trades.csv', flush=True)
