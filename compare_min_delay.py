"""
Compares WITH vs WITHOUT the MIN_DELAY_MIN=10 early-breakout protection, using the exact
same methodology as fade/backtest_fade_november_v2.py (which mirrors the live bot: SPX
only per current config.py FADE_SYMBOLS, MIN_CREDIT=$0.10 retry-until-cleared entry,
zeroed-out/EOD-flatten exit, empirical commission).

Single pass over November 2026: breakout detection NEVER skips for being early -- every
breakout is priced and traded as if MIN_DELAY_MIN didn't exist, but each row keeps
minutes_from_1100 so "WITH protection" (minutes>10) and "WITHOUT" (all breakouts) can both
be computed from one dataset without fetching anything twice.
"""
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config

TOKEN_FILE = config.OWL_TOKEN_FILE
BASE = 'https://owl-336052484516.us-central1.run.app'
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')
CACHE_DIR = Path('/tmp/fade_delay_compare_cache')
CACHE_DIR.mkdir(parents=True, exist_ok=True)

SYMBOL = 'SPX'
ANCHOR = 10.0
WIDTH = 20.0
CONTRACTS = 3
STRIKE_STEP = 5.0
OCC_ROOT = 'SPXW'
MIN_CREDIT = 0.10
RANGE_START, RANGE_END = '09:30', '11:00'
BREAKOUT_SCAN_START = '11:00'
EOD_FLATTEN_TIME = '15:45'
ZERO_OUT_THRESH = 0.005
COMMISSION_PER_CONTRACT_LEG = 1.22
LEGS_PER_ROUNDTRIP = 4
PROTECTION_MIN = 10  # the live MIN_DELAY_MIN value being tested with/without

NOV_DAYS = ['2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06',
            '2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13',
            '2026-11-16', '2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20',
            '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-27']
HALF_DAYS = {'2026-11-27'}


def owl_get_bars_period(symbol, from_, to, period, limit=5000, retries=5):
    token = TOKEN_FILE.read_text().strip()
    params = {'symbol': symbol, 'period': period, 'from': from_, 'to': to, 'limit': limit}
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
    raise RuntimeError(f'OWL fetch failed for {symbol} {from_}..{to}: {last}')


def cached(key, fetch_fn):
    f = CACHE_DIR / f'{key}.json'
    if f.exists():
        return json.loads(f.read_text())
    data = fetch_fn()
    f.write_text(json.dumps(data))
    return data


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def day_filtered_minute_map(raw_bars, day):
    out = {}
    for b in raw_bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=UTC).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def underlying_minute_map(symbol, day):
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    raw_1m = cached(f'UND1m_{symbol}_{day}', lambda: owl_get_bars_period(symbol, day, tomorrow, '1m'))
    m1 = day_filtered_minute_map(raw_1m, day)
    effective_close = '12:50' if day in HALF_DAYS else '15:30'
    reaches_close = any(t >= effective_close for t in m1)
    enough_range_bars = len([t for t in m1 if RANGE_START <= t < RANGE_END]) >= 60
    if reaches_close and enough_range_bars:
        return m1, '1m'
    raw_5m = cached(f'UND5m_{symbol}_{day}', lambda: owl_get_bars_period(symbol, day, tomorrow, '5m', limit=200))
    m5 = day_filtered_minute_map(raw_5m, day)
    if m5:
        return m5, '5m'
    return m1, '1m'


def occ_symbol(day, right, strike):
    yymmdd = day.replace('-', '')[2:]
    return f'O:{OCC_ROOT}{yymmdd}{right}{int(round(strike * 1000)):08d}'


def option_bars(day, right, strike):
    occ = occ_symbol(day, right, strike)
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    key = f'OPT_{day}_{right}_{strike}'.replace('.', 'p')
    return cached(key, lambda: owl_get_bars_period(occ, day, tomorrow, '1m'))


def probe_strike(day, right, target, step_cap=40):
    step = STRIKE_STEP
    target_rounded = round(target / step) * step
    for offset_steps in range(0, step_cap):
        for sign in ((1, -1) if offset_steps else (1,)):
            strike = target_rounded + sign * offset_steps * step
            bars = option_bars(day, right, strike)
            if bars:
                return strike, day_filtered_minute_map(bars, day)
    return None, None


def detect_breakout_no_skip(und, resolution):
    """Same as v2's detect_range_and_breakout, but NEVER returns skipped_early_breakout --
    every breakout found is classified as 'breakout' and tagged with minutes_from_1100 so
    the with/without split happens downstream, not here."""
    range_vals = {t: c for t, c in und.items() if RANGE_START <= t < RANGE_END}
    min_bars = 60 if resolution == '1m' else 12
    if len(range_vals) < min_bars:
        return {'status': 'insufficient_range_data', 'n_range_bars': len(range_vals)}
    range_hi = max(range_vals.values())
    range_lo = min(range_vals.values())

    scan = {t: c for t, c in und.items() if BREAKOUT_SCAN_START <= t < '16:00'}
    for t in sorted(scan):
        c = scan[t]
        if c > range_hi:
            side = 'high'
        elif c < range_lo:
            side = 'low'
        else:
            continue
        return {'status': 'breakout', 'range_hi': range_hi, 'range_lo': range_lo,
                'breakout_time': t, 'breakout_side': side,
                'minutes_from_1100': _mins(t) - _mins('11:00')}
    return {'status': 'no_breakout', 'range_hi': range_hi, 'range_lo': range_lo}


def find_fill(short_map, long_map, start_time, end_time='16:00'):
    all_times = sorted(t for t in (set(short_map) | set(long_map)) if start_time <= t <= end_time)
    last_short = last_long = None
    checked = []
    for t in all_times:
        if t in short_map:
            last_short = short_map[t]
        if t in long_map:
            last_long = long_map[t]
        if last_short is None or last_long is None:
            continue
        net_credit = round(last_short - last_long, 2)
        checked.append((t, net_credit))
        if net_credit > 0 and net_credit >= MIN_CREDIT:
            return t, net_credit, checked
    return None, None, checked


def merged_cost_series(short_map, long_map, start_time):
    all_times = sorted(t for t in (set(short_map) | set(long_map)) if t >= start_time)
    out = {}
    last_short = last_long = None
    for t in all_times:
        if t in short_map:
            last_short = short_map[t]
        if t in long_map:
            last_long = long_map[t]
        if last_short is not None and last_long is not None:
            out[t] = last_short - last_long
    return out


def closing_spot(und):
    candidates = [t for t in und if '15:20' <= t <= '16:10']
    if candidates:
        t = min(candidates, key=lambda tt: abs(_mins(tt) - _mins('15:45')))
    elif und:
        t = max(und)
    else:
        return None
    return und[t]


def intrinsic_cost(right, short_strike, long_strike, spot):
    if right == 'C':
        short_val, long_val = max(0.0, spot - short_strike), max(0.0, spot - long_strike)
    else:
        short_val, long_val = max(0.0, short_strike - spot), max(0.0, long_strike - spot)
    return max(short_val - long_val, 0.0)


def simulate_exit(right, short_strike, long_strike, short_map, long_map, entry_time, und):
    cost_series = merged_cost_series(short_map, long_map, entry_time)
    times = sorted(t for t in cost_series if entry_time <= t <= EOD_FLATTEN_TIME)
    for t in times:
        cost = cost_series[t]
        if cost <= ZERO_OUT_THRESH:
            return max(cost, 0.0), 'zeroed_out', t
    spot = closing_spot(und)
    if spot is not None:
        return intrinsic_cost(right, short_strike, long_strike, spot), 'eod_flatten', EOD_FLATTEN_TIME
    if times:
        t = times[-1]
        return max(cost_series[t], 0.0), 'eod_flatten_lastprint', t
    return None, 'no_data', None


def run_day(day):
    und, resolution = underlying_minute_map(SYMBOL, day)
    if not und:
        return {'day': day, 'status': 'no_underlying_data'}

    info = detect_breakout_no_skip(und, resolution)
    row = {'day': day, **info}
    if info['status'] != 'breakout':
        return row

    breakout_time = info['breakout_time']
    entry_total_min = _mins(breakout_time) + 1
    entry_trigger = f"{entry_total_min // 60:02d}:{entry_total_min % 60:02d}"
    side = info['breakout_side']

    if side == 'high':
        right = 'P'
        short_target = info['range_lo'] - ANCHOR
        long_target = short_target - WIDTH
    else:
        right = 'C'
        short_target = info['range_hi'] + ANCHOR
        long_target = short_target + WIDTH

    short_strike, short_map = probe_strike(day, right, short_target)
    long_strike, long_map = probe_strike(day, right, long_target)
    if short_strike is None or long_strike is None or short_strike == long_strike:
        row.update({'status': 'strike_probe_failed', 'right': right})
        return row

    fill_time, net_credit, checked = find_fill(short_map, long_map, entry_trigger)
    if fill_time is None:
        row.update({'status': 'never_cleared_min_credit', 'right': right,
                    'short_strike': short_strike, 'long_strike': long_strike})
        return row

    exit_val, exit_reason, exit_time = simulate_exit(
        right, short_strike, long_strike, short_map, long_map, fill_time, und)
    if exit_val is None:
        row.update({'status': 'no_exit_data'})
        return row

    pnl_gross = round((net_credit - exit_val) * 100 * CONTRACTS, 2)
    commission = round(COMMISSION_PER_CONTRACT_LEG * LEGS_PER_ROUNDTRIP * CONTRACTS, 2)
    pnl_net = round(pnl_gross - commission, 2)

    row.update({
        'status': 'traded', 'right': right, 'short_strike': short_strike, 'long_strike': long_strike,
        'entry_trigger': entry_trigger, 'fill_time': fill_time, 'net_credit': net_credit,
        'contracts': CONTRACTS, 'exit_val': round(exit_val, 3), 'exit_reason': exit_reason,
        'exit_time': exit_time, 'pnl_dollar_gross': pnl_gross, 'commission': commission,
        'pnl_dollar': pnl_net,
    })
    return row


def main():
    results = []
    for day in NOV_DAYS:
        try:
            row = run_day(day)
        except Exception as e:
            row = {'day': day, 'status': 'error', 'error': f'{type(e).__name__}: {e}'}
        results.append(row)
        print(day, row.get('status'), row.get('minutes_from_1100'),
              f"pnl=${row['pnl_dollar']:+.2f}" if row.get('status') == 'traded' else '', flush=True)

    with open('compare_min_delay_results.json', 'w') as f:
        json.dump(results, f, indent=2)

    traded = [r for r in results if r['status'] == 'traded']
    within_10 = [r for r in traded if r['minutes_from_1100'] <= PROTECTION_MIN]
    beyond_10 = [r for r in traded if r['minutes_from_1100'] > PROTECTION_MIN]

    def summarize(rs, label):
        if not rs:
            print(f'{label}: n=0')
            return
        n = len(rs)
        wins = sum(1 for r in rs if r['pnl_dollar'] > 0)
        total = sum(r['pnl_dollar'] for r in rs)
        print(f'{label}: n={n} win%={100*wins/n:.1f} total=${total:+.2f} avg=${total/n:+.2f}')

    print()
    print(f'=== Breakouts WITHIN {PROTECTION_MIN}min of 11:00 (currently SKIPPED by live protection) ===')
    summarize(within_10, 'early breakouts')
    print()
    print(f'=== Breakouts BEYOND {PROTECTION_MIN}min (currently TRADED -- protection has no effect here) ===')
    summarize(beyond_10, 'normal breakouts')
    print()
    print('=== WITH protection (current live behavior = normal breakouts only) ===')
    summarize(beyond_10, 'WITH protection')
    print('=== WITHOUT protection (normal + early breakouts both traded) ===')
    summarize(traded, 'WITHOUT protection')


if __name__ == '__main__':
    main()
