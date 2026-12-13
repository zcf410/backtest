"""
Range-Fade Spread, naked-leg variant: sell only the short strike, skip the protective long
leg entirely. Same breakout events, same entry timing, same short strike as the production
spread (fade/trades_fade_sized.csv) -- only the long leg's existence changes.

Economics: naked credit = the short leg's OWN premium (bigger than the spread's net_credit,
since net_credit = short - long and this keeps the "- long" part instead of paying it away).
Risk: unprotected -- EOD settlement is the short leg's own intrinsic value with no long leg
capping it, instead of (short - long) capped at the spread width.

Exit: zeroed out when the short leg's OWN last-trade price <= $0.005, else EOD flatten at
15:45 priced via the underlying's closing level (same date-filtered closing_spot fix as
backtest_fade_stoploss.py / backtest_fade_november.py -- from=day/to=day+1 can spill a
next-day bar into the same "15:45" HH:MM key, so spot bars are filtered to the exact day
before building the by-minute map).

Commission: naked is a single-leg trade, so only 2 legs per round trip (sell at entry, buy
back at exit), not 4 -- half the spread's commission.

Output: trades_fade_naked_leg.csv, one row per trade with both the spread's actual (gross)
result and the naked variant's result side by side for direct comparison.
"""
import csv
import json
import time
import urllib.request
import urllib.parse
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IN_CSV = Path('fade/trades_fade_sized.csv')
OUT_CSV = Path('trades_fade_naked_leg.csv')
TOKEN_FILE = Path('owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
CACHE_DIR = Path('/tmp/fade_naked_leg_cache')
SPOT_CACHE_DIR = Path('/tmp/fade_naked_leg_spot_cache')
CACHE_DIR.mkdir(parents=True, exist_ok=True)
SPOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)

NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')
OWL_OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
COMMISSION_PER_CONTRACT_LEG = {'SPX': 1.22, 'QQQ': 0.32}
LEGS_PER_ROUNDTRIP_NAKED = 2  # sell at entry, buy back at exit -- no second leg
EXIT_TIME = '15:45'
ZEROED_AT = 0.005


def owl_get_bars(symbol, day, retries=5):
    token = TOKEN_FILE.read_text().strip()
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    params = {'symbol': symbol, 'period': '1m', 'from': day, 'to': tomorrow, 'limit': 5000}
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
    raise RuntimeError(f'OWL fetch failed for {symbol} {day}: {last}')


def occ_symbol(symbol, day, right, strike):
    yymmdd = day[2:4] + day[5:7] + day[8:10]
    return f'O:{OWL_OCC_ROOT[symbol]}{yymmdd}{right}{int(round(strike * 1000)):08d}'


def day_filtered_minute_map(bars, day):
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=UTC).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def cached_short_leg_bars(symbol, day, right, strike):
    key = f'{symbol}_{day}_{right}_{strike}'.replace('.', 'p')
    f = CACHE_DIR / f'{key}.json'
    if f.exists():
        return json.loads(f.read_text())
    occ = occ_symbol(symbol, day, right, strike)
    bars = owl_get_bars(occ, day)
    f.write_text(json.dumps(bars))
    return bars


def cached_spot_bars(symbol, day):
    key = f'{symbol}_{day}'
    f = SPOT_CACHE_DIR / f'{key}.json'
    if f.exists():
        return json.loads(f.read_text())
    bars = owl_get_bars(symbol, day)
    f.write_text(json.dumps(bars))
    return bars


def closing_spot(symbol, day):
    bars = cached_spot_bars(symbol, day)
    by_minute = day_filtered_minute_map(bars, day)
    if not by_minute:
        return None
    candidates = [t for t in by_minute if '15:20' <= t <= '16:10']
    if candidates:
        def mins(hhmm):
            h, m = hhmm.split(':')
            return int(h) * 60 + int(m)
        t = min(candidates, key=lambda tt: abs(mins(tt) - mins(EXIT_TIME)))
    else:
        t = max(by_minute)
    return by_minute[t]


def naked_intrinsic(right, strike, spot):
    if right == 'C':
        return max(0.0, spot - strike)
    return max(0.0, strike - spot)


def simulate_naked(symbol, day, right, strike, entry_time, short_bars):
    m = day_filtered_minute_map(short_bars, day)
    times = sorted(t for t in m if entry_time <= t <= EXIT_TIME)
    entry_candidates = sorted(t for t in m if t >= entry_time)
    if not entry_candidates:
        return None
    entry_price = m[entry_candidates[0]]

    for t in times:
        if t < entry_candidates[0]:
            continue
        cost = m[t]
        if cost <= ZEROED_AT:
            return entry_price, max(cost, 0.0), 'zeroed_out'

    spot = closing_spot(symbol, day)
    if spot is not None:
        return entry_price, naked_intrinsic(right, strike, spot), 'eod_flatten'
    if times:
        return entry_price, max(m[times[-1]], 0.0), 'eod_flatten_lastprint'
    return entry_price, None, 'no_exit_data'


def main():
    with open(IN_CSV) as f:
        trades = list(csv.DictReader(f))

    rows = []
    missing = 0
    for i, t in enumerate(trades):
        symbol, day, right = t['symbol'], t['day'], t['sold_type']
        strike = float(t['short_strike'])
        contracts = int(t['contracts'])
        entry_time = t['entry_time']

        try:
            short_bars = cached_short_leg_bars(symbol, day, right, strike)
        except Exception as e:
            print(f'[{i+1}/{len(trades)}] {symbol} {day}: FETCH FAILED ({e}), skipping')
            missing += 1
            continue

        result = simulate_naked(symbol, day, right, strike, entry_time, short_bars)
        if result is None or result[1] is None:
            print(f'[{i+1}/{len(trades)}] {symbol} {day}: no usable short-leg data, skipping')
            missing += 1
            continue

        naked_credit, exit_cost, exit_reason = result
        naked_pnl_gross = round((naked_credit - exit_cost) * 100 * contracts, 2)
        commission = round(COMMISSION_PER_CONTRACT_LEG[symbol] * LEGS_PER_ROUNDTRIP_NAKED * contracts, 2)
        naked_pnl_net = round(naked_pnl_gross - commission, 2)

        rows.append({
            'day': day, 'symbol': symbol, 'right': right, 'strike': strike, 'contracts': contracts,
            'spread_net_credit': t['net_credit'], 'spread_pnl_dollar': t['pnl_dollar'],
            'naked_credit': round(naked_credit, 3), 'naked_exit_cost': round(exit_cost, 3),
            'naked_exit_reason': exit_reason,
            'naked_pnl_dollar_gross': naked_pnl_gross, 'naked_commission': commission,
            'naked_pnl_dollar': naked_pnl_net,
        })
        if (i + 1) % 25 == 0:
            print(f'[{i+1}/{len(trades)}] done...')

    with open(OUT_CSV, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f'\nWrote {OUT_CSV}: {len(rows)} rows ({len(trades)} input trades, {missing} skipped).')


if __name__ == '__main__':
    main()
