"""
Iron Condor (delta 0.10) backtest for November 2026, fetched fresh from OWL since the
local SQLite DB (qqq_spx_0dte_1m.sqlite) stops at 2026-10-23. Covers both sleeves:
  Main sleeve:    10:00 ET entry, 4-leg IC, short strikes picked by delta 0.10 (call
                  and put independently), width SPX 50pt / QQQ 10pt.
  Overlay sleeve: 13:00 ET entry, single-side 2-leg spread, direction by spot(13:00)
                  vs open(09:30), short strike by delta 0.10, same width.
No GEX filtering in this backtest: OWL's /gex_oi endpoint is real-time-only (no
historical lookup per the live bot's own code comments), so the live bot's SPX GEX
gate cannot be replicated for already-expired November dates. This matches the
overlay sleeve's current live config (GEX off, see trade_ic.py's OVERLAY_USE_GEX)
and extends the main sleeve's no-GEX variant (already tested against local-DB
history in ic_spx_nogex_delta010.py) into November with real OWL data.

No historical option-chain snapshot either -- strikes are found by probing OWL for
individual OCC contracts outward from spot (same technique as
../backtest_fade_november.py's probe_strike), computing BS delta from each probed
contract's price at the entry minute, until the nearest-to-0.10-delta strike is
found.

Exit: zeroed-out (<=$0.01, using a forward-filled merged cost series across all
legs) else EOD flatten priced off intrinsic value at the actual closing underlying
level (same approach as backtest_fade_november.py).
"""
import json
import time
import urllib.request
import urllib.parse
from pathlib import Path
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo
import sys
sys.path.insert(0, '.')
from ic_lib import bs_delta, implied_vol

TOKEN_FILE = Path('../live/owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
CACHE_DIR = Path('/tmp/ic_november_cache')
CACHE_DIR.mkdir(parents=True, exist_ok=True)
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

WIDTH = {'SPX': 50.0, 'QQQ': 10.0}
CONTRACTS = {'SPX': 1, 'QQQ': 1}
STRIKE_STEP = {'SPX': 5.0, 'QQQ': 1.0}
OWL_OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
TARGET_DELTA = 0.10
RISK_FREE = 0.045
ZERO_OUT_THRESH = 0.01
MULT = 100
MAIN_ENTRY_TIME = '10:00'
OVERLAY_ENTRY_TIME = '13:00'
MAX_STRIKE_PROBE_STEPS = 30

TRADING_DAYS = ['2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06',
                '2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13',
                '2026-11-16', '2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20',
                '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-27']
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


def cached_bars(key, fetch_fn):
    f = CACHE_DIR / f'{key}.json'
    if f.exists():
        return json.loads(f.read_text())
    bars = fetch_fn()
    f.write_text(json.dumps(bars))
    return bars


def day_filtered_minute_map(bars, day):
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=UTC).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def underlying_data_quality_ok(raw):
    if len(raw) < 2:
        return False
    ts = sorted(b['t'] for b in raw)
    diffs = sorted(b - a for a, b in zip(ts, ts[1:]))
    median = diffs[len(diffs) // 2]
    return median >= 30000


def underlying_bars(symbol, day):
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    key = f'UND_{symbol}_{day}'
    raw = cached_bars(key, lambda: owl_get_bars(symbol, day, tomorrow))
    if not underlying_data_quality_ok(raw):
        return None
    m = day_filtered_minute_map(raw, day)
    return {t: m[t] for t in sorted(m)}


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def option_bars(symbol, day, right, strike):
    yymmdd = day.replace('-', '')[2:]
    occ = f'O:{OWL_OCC_ROOT[symbol]}{yymmdd}{right}{int(round(strike * 1000)):08d}'
    key = f'OPT_{symbol}_{day}_{right}_{strike}'.replace('.', 'p')
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    return cached_bars(key, lambda: owl_get_bars(occ, day, tomorrow))


def price_at(bars, day, entry_time):
    m = day_filtered_minute_map(bars, day)
    at_or_after = sorted(t for t in m if t >= entry_time)
    if not at_or_after:
        return None
    return m[at_or_after[0]]


def probe_delta_strike(symbol, day, right, spot, T, entry_time, target):
    """Probe strikes outward from ATM (in the OTM direction for `right`), computing
    BS delta from each probed contract's price at entry_time, tracking the closest
    match to target delta. Stops once delta has fallen well below target (we've
    gone far enough OTM) or the probe budget is exhausted."""
    step = STRIKE_STEP[symbol]
    atm = round(spot / step) * step
    best_strike, best_diff, best_price = None, None, None
    for i in range(1, MAX_STRIKE_PROBE_STEPS + 1):
        strike = atm + i * step if right == 'C' else atm - i * step
        bars = option_bars(symbol, day, right, strike)
        price = price_at(bars, day, entry_time)
        if price is None or price <= 0:
            continue
        iv = implied_vol(price, spot, strike, T, RISK_FREE, right)
        if iv is None:
            continue
        delta = bs_delta(spot, strike, T, RISK_FREE, iv, right)
        diff = abs(abs(delta) - target)
        if best_diff is None or diff < best_diff:
            best_diff, best_strike, best_price = diff, strike, price
        if abs(delta) < target * 0.3:
            break
    return best_strike, best_price


def merged_cost_series(leg_maps, signs):
    """leg_maps: list of {HH:MM->price} dicts. signs: +1 for a short leg (we
    collected credit, so its current price is what we owe to buy back), -1 for a
    long leg (its current price is what we'd receive selling it back). Combined
    cost-to-close = sum(sign * price), forward-filled per leg."""
    all_times = sorted(set.union(*(set(m) for m in leg_maps)))
    out = {}
    last = [None] * len(leg_maps)
    for t in all_times:
        for idx, m in enumerate(leg_maps):
            if t in m:
                last[idx] = m[t]
        if all(v is not None for v in last):
            out[t] = sum(s * v for s, v in zip(signs, last))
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


def intrinsic(right, strike, spot):
    return max(0.0, spot - strike) if right == 'C' else max(0.0, strike - spot)


def simulate_exit_generic(day, legs, entry_time, und):
    """legs: list of dicts {right, strike, bars, sign}."""
    leg_maps = [day_filtered_minute_map(l['bars'], day) for l in legs]
    signs = [l['sign'] for l in legs]
    cost_series = merged_cost_series(leg_maps, signs)
    times = sorted(t for t in cost_series if entry_time <= t <= '15:45')
    for t in times:
        cost = cost_series[t]
        if cost <= ZERO_OUT_THRESH:
            return max(cost, 0.0), 'zeroed_out', t
    spot = closing_spot(und)
    if spot is not None:
        total = sum(s * intrinsic(l['right'], l['strike'], spot) for s, l in zip(signs, legs))
        return max(total, 0.0), 'eod_flatten', '15:45'
    if times:
        t = times[-1]
        return max(cost_series[t], 0.0), 'eod_flatten_lastprint', t
    return None, 'no_data', None


def build_side(symbol, day, right, spot, T, entry_time):
    """Returns (short_strike, short_price, long_strike, long_price, net_credit) for
    one side (C or P), or None if data is missing."""
    short_strike, short_price = probe_delta_strike(symbol, day, right, spot, T, entry_time, TARGET_DELTA)
    if short_strike is None:
        return None
    width = WIDTH[symbol]
    long_strike = short_strike + width if right == 'C' else short_strike - width
    long_bars = option_bars(symbol, day, right, long_strike)
    long_price = price_at(long_bars, day, entry_time)
    if long_price is None:
        return None
    net_credit = round(short_price - long_price, 2)
    if net_credit <= 0:
        return None
    return short_strike, short_price, long_strike, long_price, net_credit


def run_main_sleeve(symbol, day, und):
    T = (16 * 60 - _mins(MAIN_ENTRY_TIME)) / (24 * 60) / 365
    spot = und.get(MAIN_ENTRY_TIME) or (und[min(und, key=lambda t: abs(_mins(t) - _mins(MAIN_ENTRY_TIME)))] if und else None)
    if spot is None:
        return {'status': 'no_spot'}

    call_side = build_side(symbol, day, 'C', spot, T, MAIN_ENTRY_TIME)
    put_side = build_side(symbol, day, 'P', spot, T, MAIN_ENTRY_TIME)
    if call_side is None or put_side is None:
        return {'status': 'strike_probe_failed'}
    sc, sc_px, lc, lc_px, call_credit = call_side
    sp, sp_px, lp, lp_px, put_credit = put_side
    net_credit = round(call_credit + put_credit, 2)

    legs = [
        {'right': 'C', 'strike': sc, 'bars': option_bars(symbol, day, 'C', sc), 'sign': +1},
        {'right': 'C', 'strike': lc, 'bars': option_bars(symbol, day, 'C', lc), 'sign': -1},
        {'right': 'P', 'strike': sp, 'bars': option_bars(symbol, day, 'P', sp), 'sign': +1},
        {'right': 'P', 'strike': lp, 'bars': option_bars(symbol, day, 'P', lp), 'sign': -1},
    ]
    exit_val, exit_reason, exit_time = simulate_exit_generic(day, legs, MAIN_ENTRY_TIME, und)
    if exit_val is None:
        return {'status': 'no_exit_data'}
    contracts = CONTRACTS[symbol]
    pnl_dollar = round((net_credit - exit_val) * MULT * contracts, 2)
    return {
        'status': 'traded', 'symbol': symbol, 'day': day, 'spot': spot,
        'short_call': sc, 'long_call': lc, 'short_put': sp, 'long_put': lp,
        'net_credit': net_credit, 'exit_val': exit_val, 'exit_reason': exit_reason,
        'exit_time': exit_time, 'pnl_dollar': pnl_dollar,
        'pnl_pct': round((net_credit - exit_val) / net_credit * 100, 1) if net_credit else None,
        'hit_target': exit_reason == 'zeroed_out',
    }


def run_overlay_sleeve(symbol, day, und):
    open_bars = [t for t in und if t >= '09:30']
    open_spot = und.get('09:30') or (und[min(open_bars, key=lambda t: abs(_mins(t) - _mins('09:30')))] if open_bars else None)
    if open_spot is None:
        return {'status': 'no_open_spot'}
    spot = und.get(OVERLAY_ENTRY_TIME) or (
        und[min(und, key=lambda t: abs(_mins(t) - _mins(OVERLAY_ENTRY_TIME)))] if und else None)
    if spot is None:
        return {'status': 'no_spot'}

    close_t_min = 16 * 60
    T = (close_t_min - _mins(OVERLAY_ENTRY_TIME)) / (24 * 60) / 365
    right = 'C' if spot >= open_spot else 'P'
    side_info = build_side(symbol, day, right, spot, T, OVERLAY_ENTRY_TIME)
    if side_info is None:
        return {'status': 'strike_probe_failed'}
    s_strike, s_px, l_strike, l_px, net_credit = side_info

    legs = [
        {'right': right, 'strike': s_strike, 'bars': option_bars(symbol, day, right, s_strike), 'sign': +1},
        {'right': right, 'strike': l_strike, 'bars': option_bars(symbol, day, right, l_strike), 'sign': -1},
    ]
    exit_val, exit_reason, exit_time = simulate_exit_generic(day, legs, OVERLAY_ENTRY_TIME, und)
    if exit_val is None:
        return {'status': 'no_exit_data'}
    contracts = CONTRACTS[symbol]
    pnl_dollar = round((net_credit - exit_val) * MULT * contracts, 2)
    return {
        'status': 'traded', 'symbol': symbol, 'day': day, 'spot': spot, 'open_spot': open_spot, 'right': right,
        'short_strike': s_strike, 'long_strike': l_strike,
        'net_credit': net_credit, 'exit_val': exit_val, 'exit_reason': exit_reason,
        'exit_time': exit_time, 'pnl_dollar': pnl_dollar,
        'pnl_pct': round((net_credit - exit_val) / net_credit * 100, 1) if net_credit else None,
        'hit_target': exit_reason == 'zeroed_out',
    }


def run():
    main_rows, overlay_rows = [], []
    for symbol in ('SPX', 'QQQ'):
        for day in TRADING_DAYS:
            und = underlying_bars(symbol, day)
            if und is None:
                print(f"{symbol} {day}: bad_underlying_data")
                continue

            m = run_main_sleeve(symbol, day, und)
            m_row = {'symbol': symbol, 'day': day, 'half_day': day in HALF_DAYS, **m}
            main_rows.append(m_row)
            if m.get('status') == 'traded':
                print(f"{symbol} {day} MAIN: credit={m['net_credit']:.2f} exit={m['exit_val']:.3f}"
                      f"({m['exit_reason']}) pnl=${m['pnl_dollar']:+.0f}")
            else:
                print(f"{symbol} {day} MAIN: {m.get('status')}")

            o = run_overlay_sleeve(symbol, day, und)
            o_row = {'symbol': symbol, 'day': day, 'half_day': day in HALF_DAYS, **o}
            overlay_rows.append(o_row)
            if o.get('status') == 'traded':
                print(f"{symbol} {day} OVERLAY: {o['right']} credit={o['net_credit']:.2f} "
                      f"exit={o['exit_val']:.3f}({o['exit_reason']}) pnl=${o['pnl_dollar']:+.0f}")
            else:
                print(f"{symbol} {day} OVERLAY: {o.get('status')}")

    with open('ic_november_owl_main.json', 'w') as f:
        json.dump(main_rows, f, indent=2)
    with open('ic_november_owl_overlay.json', 'w') as f:
        json.dump(overlay_rows, f, indent=2)

    def summarize(rows, label):
        traded = [r for r in rows if r.get('status') == 'traded']
        if not traded:
            print(f"\n{label}: no trades")
            return
        n = len(traded)
        wins = [r for r in traded if r['pnl_dollar'] > 0]
        gp = sum(r['pnl_dollar'] for r in wins)
        gl = -sum(r['pnl_dollar'] for r in traded if r['pnl_dollar'] <= 0)
        pf = gp / gl if gl else float('inf')
        total = sum(r['pnl_dollar'] for r in traded)
        worst = min(r['pnl_dollar'] for r in traded)
        print(f"\n{label}: n={n} win={len(wins)/n*100:.1f}% sum$={total:+.0f} worst=${worst:.0f} PF={pf:.2f}")

    for sym in ('SPX', 'QQQ'):
        summarize([r for r in main_rows if r['symbol'] == sym], f'{sym} MAIN (10:00)')
        summarize([r for r in overlay_rows if r['symbol'] == sym], f'{sym} OVERLAY (13:00)')
    summarize(main_rows, 'ALL MAIN')
    summarize(overlay_rows, 'ALL OVERLAY')
    summarize(main_rows + overlay_rows, 'ALL COMBINED')


if __name__ == '__main__':
    t0 = time.time()
    run()
    print('elapsed', time.time() - t0)
