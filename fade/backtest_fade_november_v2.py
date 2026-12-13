"""
Range-Fade (fade) backtest for November 2026, faithfully mirroring the CURRENT
live bot (fade/trade_fade.py). This supersedes fade/backtest_fade_november.py,
which was missing the live MIN_CREDIT=$0.10 gate entirely (it only ever skipped
on net_credit<=0, "bad/crossed quotes") -- confirmed live on 2026-12-01 that a
real breakout can fire and then simply never fill because quoted credit stays
below that floor all day (log: "net credit 0.02 < $0.10 minimum; skipping").
That script's trades on 2026-11-06 (credit 0.02) and 2026-11-09 (credit 0.05)
are exactly the bug this version fixes.

  Range:    high/low of 09:30-11:00 ET underlying 1-min bars (RANGE_START/END).
  Breakout: first 1-min bar CLOSE beyond either edge, scanning from 11:00. If
            within MIN_DELAY_MIN=10 minutes of 11:00, the day is skipped
            entirely (early-breakout filter) -- not shifted to a later scan.
  Side:     broke high -> sell PUT spread anchored below range_lo (fade the
            move, bet price holds above); broke low -> sell CALL spread
            anchored above range_hi. SPX: anchor=+10, width=20, 3 contracts.
  Credit:   net_credit = short last-trade - long last-trade (OWL has no
            historical bid/ask on expired contracts; same last-trade
            convention trade_fade.py's own OWL data path and the production
            2yr backtest both use). <=0 -> bad/crossed data, keep polling.
            <$0.10 (MIN_CREDIT) -> too thin to fill, KEEP POLLING subsequent
            1-min bars (mirrors live's "will recheck next poll" retry loop)
            until either it clears $0.10 (enter there) or the day ends with
            it never clearing (day is a genuine non-trade, not a $0 row).
  Exit:     buy back when cost_to_close <= $0.005 (full decay, ZERO_OUT_THRESH)
            else flatten at EOD_FLATTEN_TIME=15:45 ET, priced off last-trade on
            both legs (or underlying intrinsic value at 15:45 if the legs'
            last-trade series doesn't reach that time, same convention as the
            superseded script's closing_spot/intrinsic_cost fallback).
  Commission: empirical SPX $1.22/contract/leg x 4 legs/round-trip, matching
            trade_fade.py's estimate_commission() and apply_commission.py.
  Symbols:  SPX only -- QQQ was dropped from live FADE_SYMBOLS in config.py.

Trading days: same 19 November 2026 sessions Iron-Condor's existing backtest
covers (2026-11-02 .. 2026-11-27, Thanksgiving 11-26 excluded, no 11-28).
"""
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

TOKEN_FILE = config.OWL_TOKEN_FILE
BASE = 'https://owl-336052484516.us-central1.run.app'
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')
CACHE_DIR = Path('/private/tmp/claude-501/-Users-xudongwu-proj-backtest/4dba6dae-91db-4b83-a012-a2a20f02afde/scratchpad/fade_nov_cache')
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# --- constants copied verbatim from fade/trade_fade.py ---
SYMBOL = 'SPX'
ANCHOR = 10.0
WIDTH = 20.0
CONTRACTS = 3
STRIKE_STEP = 5.0
OCC_ROOT = 'SPXW'
MIN_CREDIT = 0.10
MIN_DELAY_MIN = 10
RANGE_START, RANGE_END = '09:30', '11:00'
BREAKOUT_SCAN_START = '11:00'
EOD_FLATTEN_TIME = '15:45'
ZERO_OUT_THRESH = 0.005
COMMISSION_PER_CONTRACT_LEG = 1.22
LEGS_PER_ROUNDTRIP = 4

NOV_DAYS = ['2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06',
            '2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13',
            '2026-11-16', '2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20',
            '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-27']
# Day-after-Thanksgiving early close (13:00 ET) -- confirmed via OWL's own 1m feed for
# 2026-11-27 (cleanly ends at 13:03, not truncated); without this, the "did 1m reach
# 15:30" completeness check below would wrongly treat a normal early close as a data
# gap and fall back to 5m for a day whose 1m feed was actually complete.
HALF_DAYS = {'2026-11-27'}


def owl_get_bars(symbol, from_, to, limit=5000, retries=5):
    token = TOKEN_FILE.read_text().strip()
    params = {'symbol': symbol, 'period': '1m', 'from': from_, 'to': to, 'limit': limit}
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


def underlying_minute_map_v2(symbol, day):
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    raw_1m = cached(f'UND1m_{symbol}_{day}', lambda: owl_get_bars_period(symbol, day, tomorrow, '1m'))
    m1 = day_filtered_minute_map(raw_1m, day)
    effective_close = '12:50' if day in HALF_DAYS else '15:30'
    reaches_close = any(t >= effective_close for t in m1)
    enough_range_bars = len([t for t in m1 if RANGE_START <= t < RANGE_END]) >= 60
    if reaches_close and enough_range_bars:
        return m1, '1m', len(m1)
    raw_5m = cached(f'UND5m_{symbol}_{day}', lambda: owl_get_bars_period(symbol, day, tomorrow, '5m', limit=200))
    m5 = day_filtered_minute_map(raw_5m, day)
    if m5:
        return m5, '5m', len(m5)
    return m1, '1m', len(m1)


def occ_symbol(day, right, strike):
    yymmdd = day.replace('-', '')[2:]
    return f'O:{OCC_ROOT}{yymmdd}{right}{int(round(strike * 1000)):08d}'


def option_bars(day, right, strike):
    occ = occ_symbol(day, right, strike)
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    key = f'OPT_{day}_{right}_{strike}'.replace('.', 'p')
    return cached(key, lambda: owl_get_bars(occ, day, tomorrow))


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


def detect_range_and_breakout(und, resolution, day):
    range_vals = {t: c for t, c in und.items() if RANGE_START <= t < RANGE_END}
    min_bars = 60 if resolution == '1m' else 12  # ~90min at 5m resolution = 18 bars; floor a bit under for gaps
    if len(range_vals) < min_bars:
        return {'status': 'insufficient_range_data', 'n_range_bars': len(range_vals), 'resolution': resolution}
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
        minutes_from_1100 = _mins(t) - _mins('11:00')
        if minutes_from_1100 <= MIN_DELAY_MIN:
            return {'status': 'skipped_early_breakout', 'range_hi': range_hi, 'range_lo': range_lo,
                    'breakout_time': t, 'breakout_side': side, 'resolution': resolution}
        return {'status': 'breakout', 'range_hi': range_hi, 'range_lo': range_lo,
                'breakout_time': t, 'breakout_side': side, 'resolution': resolution}
    return {'status': 'no_breakout', 'range_hi': range_hi, 'range_lo': range_lo, 'resolution': resolution}


def entry_price_at_or_after(minute_map, t):
    cands = sorted(tt for tt in minute_map if tt >= t)
    if not cands:
        return None, None
    return minute_map[cands[0]], cands[0]


def find_fill(short_map, long_map, start_time, end_time='16:00'):
    """Walk 1-min bars from start_time forward; return the first time net
    credit clears MIN_CREDIT (mirrors live's poll-every-20s retry loop that
    keeps re-checking credit each cycle until it clears or the day ends).
    net_credit<=0 (bad/crossed) and net_credit<MIN_CREDIT are both just
    'not yet' -- keep scanning forward bar by bar."""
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
    und, resolution, n_bars = underlying_minute_map_v2(SYMBOL, day)
    if not und:
        return {'day': day, 'status': 'no_underlying_data'}

    info = detect_range_and_breakout(und, resolution, day)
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
        row.update({'status': 'strike_probe_failed', 'right': right,
                    'short_target': short_target, 'long_target': long_target})
        return row

    fill_time, net_credit, checked = find_fill(short_map, long_map, entry_trigger)
    if fill_time is None:
        row.update({'status': 'never_cleared_min_credit', 'right': right,
                    'short_strike': short_strike, 'long_strike': long_strike,
                    'entry_trigger': entry_trigger, 'n_bars_checked': len(checked),
                    'max_credit_seen': max((c for _, c in checked), default=None)})
        return row

    exit_val, exit_reason, exit_time = simulate_exit(
        right, short_strike, long_strike, short_map, long_map, fill_time, und)
    if exit_val is None:
        row.update({'status': 'no_exit_data', 'right': right, 'short_strike': short_strike,
                    'long_strike': long_strike, 'fill_time': fill_time, 'net_credit': net_credit})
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
        print(day, row.get('status'),
              (f"pnl=${row['pnl_dollar']:+.2f} credit={row.get('net_credit')}" if row.get('status') == 'traded' else row),
              flush=True)

    with open(Path(__file__).parent / 'fade_november_trades_v2.json', 'w') as f:
        json.dump(results, f, indent=2)

    traded = [r for r in results if r['status'] == 'traded']
    print(f"\n{len(traded)}/{len(results)} days traded. Sum pnl = ${sum(r['pnl_dollar'] for r in traded):+.2f}")
    for r in results:
        if r['status'] not in ('traded', 'no_breakout', 'skipped_early_breakout'):
            print('NON-TRIVIAL SKIP:', r)


if __name__ == '__main__':
    main()
