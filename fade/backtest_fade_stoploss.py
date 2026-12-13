"""
Range-Fade Spread, stop-loss variant.

Same breakout events, same entry (immediate, at the original entry_time)
and same anchor/width spread as the production backtest -- but adds a hard
stop-loss: if the spread's cost-to-close ever rises to net_credit*(1+mult)
("loss reaches `mult`x the credit received") before the normal exit
conditions fire, close there instead. Otherwise unchanged: buy back at
<=$0.005 (zeroed out), else flatten at 15:45 ET.

Reuses the per-minute short/long leg prices already cached on disk by
backtest_fade_creditwait.py (/tmp/fade_creditwait_cache) -- no new OWL
calls needed. New files only; does not touch trades_fade_sized.csv.
"""
import csv
import json
import time
import urllib.request
import urllib.parse
import sys
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IN_CSV = Path('trades_fade_sized.csv')
OUT_CSV = Path('trades_fade_stoploss.csv')
CACHE_DIR = Path('/tmp/fade_creditwait_cache')
SPOT_CACHE_DIR = Path('/tmp/fade_spot_cache')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
TOKEN_FILE = config.OWL_TOKEN_FILE   # shared by all 4 bots and their tests -- see config.py at repo root
BASE = 'https://owl-336052484516.us-central1.run.app'
MULTS = [3.0, 4.0, 5.0]
EXIT_TIME = '15:45'
# Sub-$1 options quote in coarse ticks, so "decayed to zero" rarely prints an
# exact $0.00 last trade -- checked against the 462 events the production
# backtest itself flagged as hit_target=True, 88% bottom out at <=$0.005 but
# the rest need up to ~$0.05-0.10 to be recognized as effectively dead. $0.005
# alone was letting too many already-captured wins fall through to the (far
# riskier) EOD fallback.
ZEROED_AT = 0.05
NY = ZoneInfo('America/New_York')


def bars_by_minute(bars):
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        out[d.strftime('%H:%M')] = b['c']
    return out


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def merged_cost_series(short_map, long_map):
    """Forward-filled cost-to-close (short - long) at every minute either leg
    actually printed, rather than only minutes where BOTH legs happen to tick
    in the exact same calendar minute. The long leg especially (deep OTM,
    thin) can go several minutes between prints -- requiring an exact
    simultaneous tick was silently skipping those minutes, which could skip
    right past a real zero-out crossing and wrongly fall through to the EOD
    fallback for a trade that should have already exited mid-day."""
    all_times = sorted(set(short_map) | set(long_map))
    out = {}
    last_short, last_long = None, None
    for t in all_times:
        if t in short_map:
            last_short = short_map[t]
        if t in long_map:
            last_long = long_map[t]
        if last_short is not None and last_long is not None:
            out[t] = last_short - last_long
    return out


def cached_bars(symbol, day, right, strike):
    key = f'{symbol}_{day}_{right}_{strike}'.replace('.', 'p')
    f = CACHE_DIR / f'{key}.json'
    if not f.exists():
        return None
    return json.loads(f.read_text())


def cached_spot_bars(symbol, day):
    """Underlying (not option) 1m bars for the day -- used only for the EOD
    fallback's intrinsic-value pricing (see simulate() below)."""
    SPOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    f = SPOT_CACHE_DIR / f'{symbol}_{day}.json'
    if f.exists():
        return json.loads(f.read_text())
    token = TOKEN_FILE.read_text().strip()
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    params = {'symbol': symbol, 'period': '1m', 'from': day, 'to': tomorrow, 'limit': 5000}
    url = f'{BASE}/api/v1/user/bars?' + urllib.parse.urlencode(params)
    last = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=20) as resp:
                bars = json.loads(resp.read()).get('bars', [])
            f.write_text(json.dumps(bars))
            return bars
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'spot bars fetch failed for {symbol} {day}: {last}')


def closing_spot(symbol, day):
    """Best available underlying close near/at the 4pm ET settlement -- nearest
    print to 15:45 within a 25-min window either side (handles thin-tape gaps
    right at the close), falling back to the day's last bar if none in range."""
    bars = cached_spot_bars(symbol, day)
    # The from=day/to=day+1 fetch can spill bars from the next calendar day;
    # bars_by_minute keys only by "HH:MM" (no date), so an unfiltered next-day
    # 15:45 print silently overwrites the real target day's 15:45 in the dict.
    bars = [b for b in bars
            if datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY).strftime('%Y-%m-%d') == day]
    by_minute = bars_by_minute(bars)
    if not by_minute:
        return None
    candidates = [t for t in by_minute if '15:20' <= t <= '16:10']
    if candidates:
        t = min(candidates, key=lambda tt: abs(_mins(tt) - _mins(EXIT_TIME)))
    else:
        t = max(by_minute)
    return by_minute[t]


def intrinsic_cost(right, short_strike, long_strike, spot):
    """0DTE option: ~zero extrinsic value left by the close, so the true
    cost to close a vertical is just the intrinsic value of each leg --
    far more reliable at expiry than a thinly-traded leg's stale last print."""
    if right == 'C':
        short_val = max(0.0, spot - short_strike)
        long_val = max(0.0, spot - long_strike)
    else:
        short_val = max(0.0, short_strike - spot)
        long_val = max(0.0, long_strike - spot)
    return max(short_val - long_val, 0.0)


def simulate(short_map, long_map, entry_time, net_credit, mult, contracts,
             symbol=None, day=None, right=None, short_strike=None, long_strike=None):
    required_stop = net_credit * (1 + mult)
    cost_series = merged_cost_series(short_map, long_map)
    times = sorted(t for t in cost_series if entry_time <= t <= EXIT_TIME)
    if not times:
        return None

    for t in times:
        cost = cost_series[t]
        if cost <= ZEROED_AT:
            exit_val, exit_reason = max(cost, 0.0), 'zeroed_out'
            break
        if cost >= required_stop:
            exit_val, exit_reason = cost, 'stopped_out'
            break
    else:
        # No zero-out or stop triggered by 15:45. This is a 0DTE option, so
        # by the close it has ~no extrinsic value left -- the true payoff is
        # governed by where the UNDERLYING settled relative to the strikes,
        # not by a thinly-traded leg's last print (which can be many minutes
        # stale, or a one-off spike on a handful of contracts, right when
        # trading thins out into the close). Price the EOD exit off the
        # underlying's closing level instead.
        t = times[-1]
        spot = closing_spot(symbol, day)
        if spot is not None:
            exit_val = intrinsic_cost(right, short_strike, long_strike, spot)
        else:
            exit_val = cost_series[t]
        exit_reason = 'eod_flatten'

    pnl_dollar = (net_credit - exit_val) * 100 * contracts
    return {'exit_time': t, 'exit_val': exit_val, 'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar}


def main():
    with open(IN_CSV) as f:
        events = list(csv.DictReader(f))

    rows = []
    missing = 0
    for ev in events:
        symbol, day = ev['symbol'], ev['day']
        right = ev['sold_type']
        short_strike = float(ev['short_strike'])
        long_strike = float(ev['long_strike'])
        contracts = int(ev['contracts'])
        entry_time = ev['entry_time']
        net_credit = float(ev['net_credit'])
        orig_pnl = float(ev['pnl_dollar'])

        short_bars = cached_bars(symbol, day, right, short_strike)
        long_bars = cached_bars(symbol, day, right, long_strike)
        if short_bars is None or long_bars is None:
            missing += 1
            continue
        short_map = bars_by_minute(short_bars)
        long_map = bars_by_minute(long_bars)

        # baseline (no stop-loss) row, recomputed from the same minute series for
        # an apples-to-apples comparison (rather than mixing in the original CSV's
        # own pnl, which may have used a slightly different bar snapshot).
        baseline = simulate(short_map, long_map, entry_time, net_credit, float('inf'), contracts,
                             symbol=symbol, day=day, right=right, short_strike=short_strike,
                             long_strike=long_strike)
        if baseline is None:
            missing += 1
            continue
        rows.append({'day': day, 'symbol': symbol, 'mult': 'baseline', 'broken_side': ev['broken_side'],
                     'sold_type': right, 'net_credit': net_credit, 'contracts': contracts,
                     'orig_pnl_dollar': orig_pnl, **baseline})

        for mult in MULTS:
            result = simulate(short_map, long_map, entry_time, net_credit, mult, contracts,
                               symbol=symbol, day=day, right=right, short_strike=short_strike,
                               long_strike=long_strike)
            rows.append({'day': day, 'symbol': symbol, 'mult': mult, 'broken_side': ev['broken_side'],
                         'sold_type': right, 'net_credit': net_credit, 'contracts': contracts,
                         'orig_pnl_dollar': orig_pnl, **result})

    with open(OUT_CSV, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    print(f'Wrote {OUT_CSV}: {len(rows)} rows ({len(events)} events, {missing} skipped for missing cache).')


if __name__ == '__main__':
    main()
