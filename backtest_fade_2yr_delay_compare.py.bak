"""
Full 2-year WITH vs WITHOUT MIN_DELAY_MIN=10 "early-breakout protection" comparison, using
the original local 1-min database (~/proj/option_history/qqq_spx_0dte_1m.sqlite) instead of
OWL -- clean, no network calls, no OWL data-quality issues (QQQ raw-tick bug, date-leak bug)
found earlier this project. Covers both SPX and QQQ, 2024-10-15 .. 2026-10-23 (508 days each,
matching the production backtest's own window).

Methodology matches fade/trade_fade.py / fade/backtest_fade_november_v2.py exactly:
  Range:    09:30-11:00 ET underlying 1-min high/low.
  Breakout: first 1-min close past either edge, scanning from 11:00. Classified with
            minutes_from_1100 but NEVER skipped here -- the with/without split happens
            downstream from one pass, so nothing is fetched or simulated twice.
  Strikes:  real listed strikes from opt_1m for that day/right (exact, no probing needed --
            this is the real historical chain, unlike the OWL-probing approximation used for
            November since expired-date option chains aren't queryable live via IBKR).
  Credit:   net_credit = short last-trade - long last-trade. MIN_CREDIT=$0.10 floor -- if
            not cleared at breakout+1min, keep scanning forward minute by minute (mirrors the
            live bot's poll-and-retry loop) until it clears or the day ends unfilled.
  Exit:     zeroed out at cost_to_close<=$0.005 (merged/forward-filled across both legs),
            else EOD flatten at 15:45 via underlying intrinsic value.
  Sizing:   SPX 3x, QQQ 6x (matches ANCHOR/WIDTH/CONTRACTS in trade_fade.py).
  Commission: empirical, SPX $1.22/contract/leg, QQQ $0.32/contract/leg, 4 legs/round trip.
"""
import json
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DB_PATH = Path.home() / 'proj/option_history/qqq_spx_0dte_1m.sqlite'
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

ANCHOR = {'SPX': 10.0, 'QQQ': 0.0}
WIDTH = 20.0
CONTRACTS = {'SPX': 3, 'QQQ': 6}
OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
MIN_CREDIT = 0.10
RANGE_START, RANGE_END = '09:30', '11:00'
EOD_FLATTEN_TIME = '15:45'
ZERO_OUT_THRESH = 0.005
COMMISSION_PER_CONTRACT_LEG = {'SPX': 1.22, 'QQQ': 0.32}
LEGS_PER_ROUNDTRIP = 4
PROTECTION_MIN = 10


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def ts_to_hhmm(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000, tz=UTC).astimezone(NY).strftime('%H:%M')


def load_underlying_days(conn, symbol):
    cur = conn.execute("SELECT DISTINCT day FROM und_1m WHERE sym=? ORDER BY day", (symbol,))
    return [r[0] for r in cur.fetchall()]


def load_underlying_minute_map(conn, symbol, day):
    """Returns {HH:MM: (h, l, c)} -- the range needs bar HIGH/LOW (matches
    fade/trade_fade.py's update_range_and_breakout: state.range_hi/lo = max(b['h'])/min(b['l'])),
    while the breakout scan compares each bar's CLOSE against that range."""
    cur = conn.execute("SELECT ts, h, l, c FROM und_1m WHERE sym=? AND day=? ORDER BY ts", (symbol, day))
    out = {}
    for ts, h, l, c in cur.fetchall():
        out[ts_to_hhmm(ts)] = (h, l, c)
    return out


def occ_prefix(symbol, day):
    yymmdd = day.replace('-', '')[2:]
    return f'O:{OCC_ROOT[symbol]}{yymmdd}'


def available_strikes(conn, symbol, day, right):
    prefix = occ_prefix(symbol, day) + right
    cur = conn.execute("SELECT DISTINCT contract FROM opt_1m WHERE day=? AND contract LIKE ?",
                        (day, prefix + '%'))
    strikes = []
    for (contract,) in cur.fetchall():
        suffix = contract[len(prefix):]
        try:
            strikes.append(float(int(suffix)) / 1000.0)
        except ValueError:
            continue
    return sorted(strikes)


def nearest_strike(strikes, target):
    if not strikes:
        return None
    return min(strikes, key=lambda s: abs(s - target))


def option_minute_map(conn, day, contract):
    cur = conn.execute("SELECT ts, c FROM opt_1m WHERE day=? AND contract=? ORDER BY ts", (day, contract))
    out = {}
    for ts, c in cur.fetchall():
        out[ts_to_hhmm(ts)] = c
    return out


def detect_breakout_no_skip(und):
    range_vals = {t: v for t, v in und.items() if RANGE_START <= t < RANGE_END}
    if len(range_vals) < 60:
        return {'status': 'insufficient_range_data', 'n_range_bars': len(range_vals)}
    range_hi = max(v[0] for v in range_vals.values())  # bar HIGH
    range_lo = min(v[1] for v in range_vals.values())  # bar LOW
    scan = {t: v[2] for t, v in und.items() if '11:00' <= t < '16:00'}  # bar CLOSE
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


def _nearest_price(leg_map, start_time):
    """Nearest-in-time print to start_time, either direction, ties toward forward.
    Two separate real cases from the production ledger needed this, not just one
    direction: (1) QQQ 2024-10-18's long leg 473P went quiet after 11:19 and didn't
    print again until 11:57 -- backward (11:19, $0.01, 14min away) is nearer than
    forward (11:57, 24min away), and production matches backward there. (2) QQQ
    2026-06-17's short leg 736C simply skipped the exact entry minute (14:03) with
    prints at 14:02 ($0.65) and 14:04 ($0.48) equidistant either side -- production's
    logged credit (0.47) only reconciles with the forward (14:04) print, not backward.
    A plain backward-only carry-forward (this function's predecessor) matched case 1
    but got case 2 wrong by $0.17/contract; nearest-in-time-ties-forward matches both."""
    before = sorted(t for t in leg_map if t <= start_time)
    after = sorted(t for t in leg_map if t > start_time)
    if not before and not after:
        return None
    if not before:
        return leg_map[after[0]]
    if not after:
        return leg_map[before[-1]]
    tb, ta = before[-1], after[0]
    dist_b = _mins(start_time) - _mins(tb)
    dist_a = _mins(ta) - _mins(start_time)
    return leg_map[ta] if dist_a <= dist_b else leg_map[tb]


def _seed_last_prices(short_map, long_map, start_time):
    return _nearest_price(short_map, start_time), _nearest_price(long_map, start_time)


def find_fill(short_map, long_map, start_time, end_time='16:00'):
    last_short, last_long = _seed_last_prices(short_map, long_map, start_time)
    if last_short is not None and last_long is not None:
        net_credit = round(last_short - last_long, 2)
        if net_credit > 0 and net_credit >= MIN_CREDIT:
            return start_time, net_credit
    all_times = sorted(t for t in (set(short_map) | set(long_map)) if start_time < t <= end_time)
    for t in all_times:
        if t in short_map:
            last_short = short_map[t]
        if t in long_map:
            last_long = long_map[t]
        if last_short is None or last_long is None:
            continue
        net_credit = round(last_short - last_long, 2)
        if net_credit > 0 and net_credit >= MIN_CREDIT:
            return t, net_credit
    return None, None


def merged_cost_series(short_map, long_map, start_time):
    last_short, last_long = _seed_last_prices(short_map, long_map, start_time)
    out = {}
    if last_short is not None and last_long is not None:
        out[start_time] = last_short - last_long
    all_times = sorted(t for t in (set(short_map) | set(long_map)) if t > start_time)
    for t in all_times:
        if t in short_map:
            last_short = short_map[t]
        if t in long_map:
            last_long = long_map[t]
        if last_short is not None and last_long is not None:
            out[t] = last_short - last_long
    return out


def closing_spot(und):
    """EOD settlement price -- CLOSE of the nearest bar to 15:45, not high/low."""
    candidates = [t for t in und if '15:20' <= t <= '16:10']
    if candidates:
        t = min(candidates, key=lambda tt: abs(_mins(tt) - _mins('15:45')))
    elif und:
        t = max(und)
    else:
        return None
    return und[t][2]


def intrinsic_cost(right, short_strike, long_strike, spot):
    if right == 'C':
        short_val, long_val = max(0.0, spot - short_strike), max(0.0, spot - long_strike)
    else:
        short_val, long_val = max(0.0, short_strike - spot), max(0.0, long_strike - spot)
    return max(short_val - long_val, 0.0)


def simulate_exit(right, short_strike, long_strike, short_map, long_map, entry_time, und):
    # Full-day merged series (not capped at EOD_FLATTEN_TIME) -- the EOD-flatten price below
    # needs to look at real prints up to ~16:10 to find the nearest one to 15:45, same as
    # closing_spot() does for the underlying.
    cost_series = merged_cost_series(short_map, long_map, entry_time)
    times = sorted(t for t in cost_series if entry_time <= t <= EOD_FLATTEN_TIME)
    for t in times:
        cost = cost_series[t]
        if cost <= ZERO_OUT_THRESH:
            return max(cost, 0.0), 'zeroed_out'
    # Never zeroed out by 15:45 -- this is a clean local database (not OWL's sparse/stale
    # last-trade prints), so prefer the REAL option cost nearest 15:45 over an intrinsic-value
    # approximation. Confirmed wrong on QQQ 2025-08-27: intrinsic value said $0.00 (spot looked
    # safely OTM) while the real option prices showed $0.87 real extrinsic value still priced
    # in at 15:45 -- a genuine win that intrinsic-value would have misreported as a loser, sign
    # flipped. Intrinsic value is kept only as a last-resort fallback if no option prints exist
    # anywhere near the close at all.
    near_close = [t for t in cost_series if '15:20' <= t <= '16:10']
    if near_close:
        t = min(near_close, key=lambda tt: abs(_mins(tt) - _mins('15:45')))
        return max(cost_series[t], 0.0), 'eod_flatten'
    spot = closing_spot(und)
    if spot is not None:
        return intrinsic_cost(right, short_strike, long_strike, spot), 'eod_flatten_intrinsic_fallback'
    if times:
        return max(cost_series[times[-1]], 0.0), 'eod_flatten_lastprint'
    return None, 'no_data'


def run_day(conn, symbol, day):
    und = load_underlying_minute_map(conn, symbol, day)
    if not und:
        return {'symbol': symbol, 'day': day, 'status': 'no_underlying_data'}

    info = detect_breakout_no_skip(und)
    row = {'symbol': symbol, 'day': day, **info}
    if info['status'] != 'breakout':
        return row

    breakout_time = info['breakout_time']
    entry_total_min = _mins(breakout_time) + 1
    entry_trigger = f"{entry_total_min // 60:02d}:{entry_total_min % 60:02d}"
    side = info['breakout_side']
    anchor = ANCHOR[symbol]

    if side == 'high':
        right = 'P'
        short_target = info['range_lo'] - anchor
        long_target = short_target - WIDTH
    else:
        right = 'C'
        short_target = info['range_hi'] + anchor
        long_target = short_target + WIDTH

    strikes = available_strikes(conn, symbol, day, right)
    short_strike = nearest_strike(strikes, short_target)
    long_strike = nearest_strike(strikes, long_target)
    if short_strike is None or long_strike is None or short_strike == long_strike:
        row.update({'status': 'strike_selection_failed', 'right': right})
        return row

    occ_pfx = occ_prefix(symbol, day) + right
    short_contract = f'{occ_pfx}{int(round(short_strike * 1000)):08d}'
    long_contract = f'{occ_pfx}{int(round(long_strike * 1000)):08d}'
    short_map = option_minute_map(conn, day, short_contract)
    long_map = option_minute_map(conn, day, long_contract)
    if not short_map or not long_map:
        row.update({'status': 'no_option_data', 'right': right,
                    'short_strike': short_strike, 'long_strike': long_strike})
        return row

    fill_time, net_credit = find_fill(short_map, long_map, entry_trigger)
    if fill_time is None:
        row.update({'status': 'never_cleared_min_credit', 'right': right,
                    'short_strike': short_strike, 'long_strike': long_strike})
        return row

    exit_val, exit_reason = simulate_exit(right, short_strike, long_strike, short_map, long_map, fill_time, und)
    if exit_val is None:
        row.update({'status': 'no_exit_data'})
        return row

    contracts = CONTRACTS[symbol]
    pnl_gross = round((net_credit - exit_val) * 100 * contracts, 2)
    commission = round(COMMISSION_PER_CONTRACT_LEG[symbol] * LEGS_PER_ROUNDTRIP * contracts, 2)
    pnl_net = round(pnl_gross - commission, 2)

    row.update({
        'status': 'traded', 'right': right, 'short_strike': short_strike, 'long_strike': long_strike,
        'entry_trigger': entry_trigger, 'fill_time': fill_time, 'net_credit': net_credit,
        'contracts': contracts, 'exit_val': round(exit_val, 3), 'exit_reason': exit_reason,
        'pnl_dollar_gross': pnl_gross, 'commission': commission, 'pnl_dollar': pnl_net,
    })
    return row


def main():
    conn = sqlite3.connect(str(DB_PATH))
    results = []
    for symbol in ('SPX', 'QQQ'):
        days = load_underlying_days(conn, symbol)
        print(f'{symbol}: {len(days)} days')
        for i, day in enumerate(days):
            row = run_day(conn, symbol, day)
            results.append(row)
            if (i + 1) % 100 == 0:
                print(f'  [{symbol}] {i+1}/{len(days)} done')
    conn.close()

    with open('fade_2yr_delay_compare.json', 'w') as f:
        json.dump(results, f, indent=2)

    from collections import Counter
    print('\nStatus breakdown:', Counter(r['status'] for r in results))

    traded = [r for r in results if r['status'] == 'traded']

    def summarize(rs, label):
        if not rs:
            print(f'{label}: n=0')
            return
        n = len(rs)
        wins = sum(1 for r in rs if r['pnl_dollar'] > 0)
        total = sum(r['pnl_dollar'] for r in rs)
        print(f'{label}: n={n:4d} win%={100*wins/n:5.1f} total=${total:+12,.2f} avg=${total/n:+8.2f}')

    for symbol in ('SPX', 'QQQ', None):
        rs = traded if symbol is None else [r for r in traded if r['symbol'] == symbol]
        label = symbol or 'COMBINED'
        print(f'\n--- {label} ---')
        within = [r for r in rs if r['minutes_from_1100'] <= PROTECTION_MIN]
        beyond = [r for r in rs if r['minutes_from_1100'] > PROTECTION_MIN]
        summarize(within, f'  early (within {PROTECTION_MIN}min, currently SKIPPED)')
        summarize(beyond, f'  WITH protection (= normal breakouts only)')
        summarize(rs, f'  WITHOUT protection (all breakouts)')


if __name__ == '__main__':
    main()
