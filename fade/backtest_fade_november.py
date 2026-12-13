"""
Range-Fade Spread, extended through November 2026 -- same methodology as the production
2yr backtest (trades_fade_sized.csv, which stops 2026-10-23) and the live bot
(live/trade_fade.py), run fresh via OWL for the days the production ledger doesn't cover yet.

Range: 09:30-11:00 ET high/low. Breakout: first 1-min close past either edge at/after 11:00,
skipped entirely if within MIN_DELAY_MIN of 11:00 (same early-breakout filter as live).
Entry: 1min after breakout, net_credit = short last-trade - long last-trade. Anchor/width
and flat sizing (SPX 3x, QQQ 6x) match ANCHOR/WIDTH/CONTRACTS in live/trade_fade.py exactly.
Exit: zeroed out (cost_to_close<=$0.005, using a forward-filled merged cost series across
both legs -- see merged_cost_series, same fix as backtest_fade_stoploss.py) else EOD flatten
at 15:45 priced off the underlying's actual closing level via intrinsic value (same date-leak
fix as backtest_fade_stoploss.py's closing_spot -- spot bars are filtered to the exact target
day before building the by-minute lookup).

No live IBKR option-chain access for already-expired dates, so strikes are found the same way
the standalone Mag7/SB backtests in this project do it: probe OWL for the nearest strike that
actually has real prints that day, expanding outward from the anchor/width target.

Commission (empirical from live fills, same as apply_commission.py): SPX $1.22/contract/leg,
QQQ $0.32/contract/leg, 4 legs/round trip.
"""
import json
import time
import urllib.request
import urllib.parse
import sys
from pathlib import Path
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN_FILE = config.OWL_TOKEN_FILE   # shared by all 4 bots and their tests -- see config.py at repo root
BASE = 'https://owl-336052484516.us-central1.run.app'
CACHE_DIR = Path('/tmp/fade_november_cache')
CACHE_DIR.mkdir(parents=True, exist_ok=True)
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

ANCHOR = {'SPX': 10.0, 'QQQ': 0.0}
WIDTH = 20.0
CONTRACTS = {'SPX': 3, 'QQQ': 6}
STRIKE_STEP = {'SPX': 5.0, 'QQQ': 1.0}
OWL_OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
COMMISSION_PER_CONTRACT_LEG = {'SPX': 1.22, 'QQQ': 0.32}
LEGS_PER_ROUNDTRIP = 4

RANGE_START = dtime(9, 30)
RANGE_END = dtime(11, 0)
BREAKOUT_SCAN_START = dtime(11, 0)
MIN_DELAY_MIN = 10
EOD_FLATTEN_TIME = dtime(15, 45)
ZEROED_AT = 0.005

TRADING_DAYS = ['2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06',
                '2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13',
                '2026-11-16', '2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20',
                '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-27']
# 2026-11-26 (Thanksgiving) excluded -- market closed.
HALF_DAYS = {'2026-11-27'}  # early close 13:00 ET -- flagged, handled by checking what data
                             # OWL actually returns rather than assuming a fixed late schedule.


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


def cached_bars(key, fetch_fn):
    f = CACHE_DIR / f'{key}.json'
    if f.exists():
        return json.loads(f.read_text())
    bars = fetch_fn()
    f.write_text(json.dumps(bars))
    return bars


def day_filtered_minute_map(bars, day):
    """Dedupe OWL's duplicate-emission and filter out any bar that leaked in from a
    different calendar day (the from=day/to=day+1 fetch can spill into day+1; keying
    only by HH:MM silently lets a wrong-day bar overwrite the right one)."""
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=UTC).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def underlying_data_quality_ok(raw):
    """OWL's 'period=1m' request for QQQ (equity, heavy tick volume) sometimes silently
    serves raw sub-second trade ticks instead of aggregated 1min bars for a historical
    date (observed 2026-11-02/03: 5000 'bars' spanning only ~2.6 real hours, ms-level
    gaps) -- intermittent, not every day, no API param found to fix it (sort/order/
    direction all no-ops; 'to' only accepts date granularity so can't be narrowed finer).
    Detect it: real 1m bars have ~60000ms gaps; raw ticks are ms-to-low-second gaps."""
    if len(raw) < 2:
        return False
    ts = sorted(b['t'] for b in raw)
    diffs = [b - a for a, b in zip(ts, ts[1:])]
    diffs.sort()
    median = diffs[len(diffs) // 2]
    return median >= 30000  # real minute bars should mostly show ~60000ms gaps


def underlying_bars(symbol, day):
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    key = f'UND_{symbol}_{day}'
    raw = cached_bars(key, lambda: owl_get_bars(symbol, day, tomorrow))
    if not underlying_data_quality_ok(raw):
        return None  # signals bad/raw-tick data to the caller
    m = day_filtered_minute_map(raw, day)
    return {t: m[t] for t in sorted(m)}  # ordered HH:MM -> close


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def detect_range_and_breakout(symbol, day, und):
    """Mirrors live/trade_fade.py's update_range_and_breakout, applied to a full-day
    static bar map instead of an incrementally-growing one."""
    range_vals = {t: c for t, c in und.items() if '09:30' <= t < '11:00'}
    if len(range_vals) < 60:  # data-quality floor; a full 90min window has ~90 bars
        return {'status': 'insufficient_range_data', 'n_range_bars': len(range_vals)}
    range_hi = max(range_vals.values())
    range_lo = min(range_vals.values())

    # Bounded to regular hours (<16:00) -- QQQ trades extended hours too, and the live bot
    # never scans past this in practice (it simply stops polling after MARKET_CLOSE), so an
    # unbounded scan here can misread an after-hours price move as a late "breakout" (caught
    # on 2026-11-17 QQQ: an extended-hours print registered as breaking out at 19:00).
    scan = {t: c for t, c in und.items() if '11:00' <= t < '16:00'}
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
                    'breakout_time': t, 'breakout_side': side}
        return {'status': 'breakout', 'range_hi': range_hi, 'range_lo': range_lo,
                'breakout_time': t, 'breakout_side': side}
    return {'status': 'no_breakout', 'range_hi': range_hi, 'range_lo': range_lo}


def option_bars(symbol, day, right, strike):
    yymmdd = day.replace('-', '')[2:]
    occ = f'O:{OWL_OCC_ROOT[symbol]}{yymmdd}{right}{int(strike * 1000):08d}'
    key = f'OPT_{symbol}_{day}_{right}_{strike}'.replace('.', 'p')
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    return cached_bars(key, lambda: owl_get_bars(occ, day, tomorrow))


def probe_strike(symbol, day, right, target):
    """Find the nearest strike (stepping by STRIKE_STEP) that actually has real OWL
    prints that day -- no live option-chain access for an already-expired date."""
    step = STRIKE_STEP[symbol]
    target_rounded = round(target / step) * step
    for offset_steps in range(0, 41):
        for sign in ((1, -1) if offset_steps else (1,)):
            strike = target_rounded + sign * offset_steps * step
            bars = option_bars(symbol, day, right, strike)
            if bars:
                return strike, bars
    return None, None


def merged_cost_series(short_map, long_map):
    all_times = sorted(set(short_map) | set(long_map))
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


def closing_spot(symbol, day, und):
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
        short_val = max(0.0, spot - short_strike)
        long_val = max(0.0, spot - long_strike)
    else:
        short_val = max(0.0, short_strike - spot)
        long_val = max(0.0, long_strike - spot)
    return max(short_val - long_val, 0.0)


def simulate_exit(symbol, day, right, short_strike, long_strike, short_bars, long_bars, entry_time, und):
    short_map = day_filtered_minute_map(short_bars, day)
    long_map = day_filtered_minute_map(long_bars, day)
    cost_series = merged_cost_series(short_map, long_map)
    times = sorted(t for t in cost_series if entry_time <= t <= '15:45')
    for t in times:
        cost = cost_series[t]
        if cost <= ZEROED_AT:
            return max(cost, 0.0), 'zeroed_out', t
    spot = closing_spot(symbol, day, und)
    if spot is not None:
        return intrinsic_cost(right, short_strike, long_strike, spot), 'eod_flatten', '15:45'
    if times:
        t = times[-1]
        return max(cost_series[t], 0.0), 'eod_flatten_lastprint', t
    return None, 'no_data', None


def entry_price(bars, day, entry_time):
    m = day_filtered_minute_map(bars, day)
    at_or_after = sorted(t for t in m if t >= entry_time)
    if not at_or_after:
        return None
    return m[at_or_after[0]]


def run():
    results = []
    for symbol in ('SPX', 'QQQ'):
        for day in TRADING_DAYS:
            und = underlying_bars(symbol, day)
            if und is None:
                row = {'symbol': symbol, 'day': day, 'half_day': day in HALF_DAYS,
                       'status': 'bad_underlying_data'}
                results.append(row)
                print(f"{symbol} {day}: bad_underlying_data (OWL served raw ticks, not 1m bars)")
                continue
            info = detect_range_and_breakout(symbol, day, und)
            row = {'symbol': symbol, 'day': day, 'half_day': day in HALF_DAYS, **info}
            if info['status'] != 'breakout':
                results.append(row)
                print(f"{symbol} {day}: {info['status']}" +
                      (f" (breakout {info.get('breakout_side')} at {info.get('breakout_time')})"
                       if info['status'] == 'skipped_early_breakout' else ''))
                continue

            breakout_time = info['breakout_time']
            entry_total_min = _mins(breakout_time) + 1
            entry_time = f"{entry_total_min // 60:02d}:{entry_total_min % 60:02d}"
            side = info['breakout_side']
            anchor = ANCHOR[symbol]
            width = WIDTH
            if side == 'high':
                right = 'P'
                short_target = info['range_lo'] - anchor
                long_target = short_target - width
            else:
                right = 'C'
                short_target = info['range_hi'] + anchor
                long_target = short_target + width

            short_strike, short_bars = probe_strike(symbol, day, right, short_target)
            long_strike, long_bars = probe_strike(symbol, day, right, long_target)
            if short_strike is None or long_strike is None or short_strike == long_strike:
                row.update({'status': 'strike_probe_failed', 'right': right})
                results.append(row)
                print(f"{symbol} {day}: strike probe failed (right={right} short_target={short_target} long_target={long_target})")
                continue

            short_entry = entry_price(short_bars, day, entry_time)
            long_entry = entry_price(long_bars, day, entry_time)
            if short_entry is None or long_entry is None:
                row.update({'status': 'no_entry_price', 'right': right,
                            'short_strike': short_strike, 'long_strike': long_strike})
                results.append(row)
                print(f"{symbol} {day}: no entry price available at/after {entry_time}")
                continue

            net_credit = round(short_entry - long_entry, 2)
            if net_credit <= 0:
                # Same guard as live/trade_fade.py's try_enter() -- a non-positive credit
                # means crossed/bad last-trade prints at that instant, not a real signal.
                row.update({'status': 'bad_credit', 'right': right, 'short_strike': short_strike,
                            'long_strike': long_strike, 'net_credit': net_credit})
                results.append(row)
                print(f"{symbol} {day}: net credit {net_credit} <= 0; skipping (bad/crossed quotes).")
                continue
            exit_val, exit_reason, exit_time = simulate_exit(
                symbol, day, right, short_strike, long_strike, short_bars, long_bars, entry_time, und)
            if exit_val is None:
                row.update({'status': 'no_exit_data'})
                results.append(row)
                print(f"{symbol} {day}: no exit data")
                continue

            contracts = CONTRACTS[symbol]
            pnl_gross = round((net_credit - exit_val) * 100 * contracts, 2)
            commission = round(COMMISSION_PER_CONTRACT_LEG[symbol] * LEGS_PER_ROUNDTRIP * contracts, 2)
            pnl_net = round(pnl_gross - commission, 2)

            row.update({
                'status': 'traded', 'right': right, 'short_strike': short_strike, 'long_strike': long_strike,
                'entry_time': entry_time, 'net_credit': net_credit, 'contracts': contracts,
                'exit_val': exit_val, 'exit_reason': exit_reason, 'exit_time': exit_time,
                'pnl_dollar_gross': pnl_gross, 'commission': commission, 'pnl_dollar': pnl_net,
            })
            results.append(row)
            print(f"{symbol} {day}: TRADED side={side} {right} {short_strike}/{long_strike} "
                  f"credit={net_credit:.2f} exit={exit_val:.3f}({exit_reason}) "
                  f"pnl_net=${pnl_net:+.0f} (gross ${pnl_gross:+.0f})")

    with open('trades_fade_november.json', 'w') as f:
        json.dump(results, f, indent=2)
    print(f"\nWrote trades_fade_november.json ({len(results)} rows)")


if __name__ == '__main__':
    run()
