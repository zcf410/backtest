"""
SOXL Range-Fade: sweep spread width as 1%/2%/3%/4%/5% of spot (anchor still
0, same Friday-only/09:30-11:00 range/10-min-delay/zero-out-or-15:45-flatten
rules as soxl_fade_backtest.py). The short leg (sold at the untouched range
edge) doesn't depend on width, so it's resolved once per (day) and reused
across all 5 width levels -- only the long/protective leg is re-probed per
width, roughly halving the OWL call volume vs. running 5 independent passes.
"""
import sys, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, 'live')
import trade_fade as tf
import pandas as pd

SYMBOL = 'SOXL'
END = dt.date(2026, 11, 13)
START = END - dt.timedelta(days=365 * 2)
RANGE_START = dt.time(9, 30)
RANGE_END = dt.time(11, 0)
MIN_DELAY_MIN = 10
EOD_FLATTEN = dt.time(15, 45)
ZERO_OUT_THRESH = 0.005
WIDTH_PCTS = [0.01, 0.02, 0.03, 0.04, 0.05]

NY_bars_cache = {}

def fetch_day_bars(symbol, day, retries=1):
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

def occ(symbol, day, right, strike):
    yymmdd = day.strftime('%y%m%d')
    return f'O:{symbol}{yymmdd}{right}{int(round(strike*1000)):08d}'

def candidate_increments(spot):
    if spot < 30: return [1, 0.5, 2.5, 5]
    if spot < 100: return [1, 2.5, 0.5, 5, 10]
    if spot < 300: return [5, 2.5, 10, 1]
    return [5, 10, 2.5, 20]

def find_real_leg(symbol, day, right, target):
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

def resolve_short_leg(symbol, day):
    """Everything that doesn't depend on width. Returns a dict or (None, skip_reason)."""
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

    short_strike, short_bars = find_real_leg(symbol, day, right, short_target)
    if short_strike is None:
        return None, 'no_strike'

    entry_trigger = (breakout_time + dt.timedelta(minutes=1)).time()
    short_entry_bar = bar_at_or_after(short_bars, entry_trigger)
    if short_entry_bar is None:
        return None, 'no_strike'

    return {
        'spot': spot, 'side': breakout_side, 'right': right,
        'short_strike': short_strike, 'short_bars': short_bars,
        'short_entry_bar': short_entry_bar, 'entry_trigger': entry_trigger,
    }, None

def process_width(symbol, day, ctx, width_pct):
    """ctx = output of resolve_short_leg. Returns (trade_dict_or_None, skip_reason_or_None)."""
    spot, right = ctx['spot'], ctx['right']
    short_strike, short_bars, short_entry_bar = ctx['short_strike'], ctx['short_bars'], ctx['short_entry_bar']
    width_target = max(0.5, round(spot * width_pct, 1))

    if right == 'P':
        long_strike, long_bars = find_real_leg(symbol, day, right, short_strike - width_target)
    else:
        long_strike, long_bars = find_real_leg(symbol, day, right, short_strike + width_target)
    if long_strike is None or long_strike == short_strike:
        return None, 'no_strike'

    long_entry_bar = bar_at_or_after(long_bars, ctx['entry_trigger'])
    if long_entry_bar is None:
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
        'day': str(day), 'width_pct': width_pct, 'spot': spot, 'side': ctx['side'], 'right': right,
        'short_strike': short_strike, 'long_strike': long_strike,
        'net_credit': net_credit, 'exit_cost': exit_cost, 'exit_reason': reason, 'pnl_dollar': pnl_dollar,
    }
    return trade, None

def process_day(symbol, day):
    """Returns list of (width_pct, trade_or_None, skip_reason_or_None)."""
    ctx, skip = resolve_short_leg(symbol, day)
    if ctx is None:
        return [(w, None, skip) for w in WIDTH_PCTS]
    out = []
    for w in WIDTH_PCTS:
        trade, s = process_width(symbol, day, ctx, w)
        out.append((w, trade, s))
    return out

if __name__ == '__main__':
    fridays = all_fridays(START, END)
    print(f'{len(fridays)} Fridays in range {START}..{END}, widths={WIDTH_PCTS}', flush=True)

    results = {w: {'trades': [], 'skipped': {}} for w in WIDTH_PCTS}
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(process_day, SYMBOL, day): day for day in fridays}
        for fut in as_completed(futs):
            day = futs[fut]
            try:
                rows = fut.result()
            except Exception as e:
                rows = [(w, None, f'error:{e}') for w in WIDTH_PCTS]
            for w, trade, skip in rows:
                if trade:
                    results[w]['trades'].append(trade)
                elif skip:
                    results[w]['skipped'][skip] = results[w]['skipped'].get(skip, 0) + 1
            done += 1
            if done % 10 == 0:
                print(f'  ...{done}/{len(fridays)} days done ({time.time()-t0:.0f}s)', flush=True)

    years = (END - START).days / 365.25
    all_trades = []
    for w in WIDTH_PCTS:
        trades = results[w]['trades']
        skipped = results[w]['skipped']
        all_trades.extend(trades)
        df = pd.DataFrame(trades)
        n = len(df)
        if n:
            df = df.sort_values('day').reset_index(drop=True)
            win = (df.pnl_dollar > 0).mean() * 100
            cum = df.pnl_dollar.cumsum()
            max_dd = (cum - cum.cummax()).min()
            width_per_trade = (df.long_strike - df.short_strike).abs()
            required_capital = (width_per_trade * 100 - df.net_credit * 100).max()
            annualized_pct = (df.pnl_dollar.sum() / required_capital) / years * 100 if required_capital else float('nan')
            print(f'width={int(w*100)}%: n={n} win={win:.1f}% sum=${df.pnl_dollar.sum():+.0f} avg=${df.pnl_dollar.mean():+.0f} '
                  f'worst=${df.pnl_dollar.min():.0f} best=${df.pnl_dollar.max():.0f} max_dd=${max_dd:.0f} '
                  f'ann_return={annualized_pct:+.1f}%  skipped={skipped}', flush=True)
        else:
            print(f'width={int(w*100)}%: NO TRADES  skipped={skipped}', flush=True)

    out = pd.DataFrame(all_trades)
    out.to_csv('weekly_ic/soxl_width_sweep_trades.csv', index=False)
    print(f'\nTotal trades: {len(out)}  ({time.time()-t0:.0f}s total)  -> weekly_ic/soxl_width_sweep_trades.csv', flush=True)
