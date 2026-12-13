"""
Sweep a stop-loss (10%-50% below entry price) for the SPX 3-bar 30-min
structure breakout strategy, with the profit target fixed at the
original +20%. Reuses the entries and cached option/underlying bars from
backtest_spx_3bar_buy.py -- no new OWL calls needed.

Stop-loss definition: exit early if the option's price drops to
entry_price * (1 - stop_pct) -- i.e. "stop_pct" is how much of the
premium paid you're willing to lose before cutting it, same convention
as a literal "X% stop loss" on a long option.
"""
import csv
import json
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

ENTRIES_CSV = Path('trades_spx_3bar_entries.csv')
SPOT_CACHE_DIR = Path('/tmp/spx_3bar_spot_cache')
OPT_CACHE_DIR = Path('/tmp/spx_3bar_opt_cache')
EXIT_TIME = '15:45'
TARGET_MULT = 1.20  # fixed, the original +20% profit target
STOP_PCTS = [0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50]
NY = ZoneInfo('America/New_York')


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def close_map_on_day(bars, day):
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def load_spot(day):
    f = SPOT_CACHE_DIR / f'SPX_{day}.json'
    if not f.exists():
        return {}
    return close_map_on_day(json.loads(f.read_text()), day)


def load_option(day, right, strike):
    key = f'{day}_{right}_{strike}'.replace('.', 'p')
    f = OPT_CACHE_DIR / f'{key}.json'
    if not f.exists():
        return {}
    return close_map_on_day(json.loads(f.read_text()), day)


def closing_spot(spot_map):
    candidates = [t for t in spot_map if '15:20' <= t <= '16:10']
    if candidates:
        t = min(candidates, key=lambda tt: abs(_mins(tt) - _mins(EXIT_TIME)))
    elif spot_map:
        t = max(spot_map)
    else:
        return None
    return spot_map[t]


def simulate(opt_map, spot_map, entry_t, entry_price, strike, right, target_mult, stop_pct):
    target = entry_price * target_mult
    stop_level = entry_price * (1 - stop_pct)
    scan_times = sorted(t for t in opt_map if entry_t <= t <= EXIT_TIME)
    for t in scan_times:
        px = opt_map[t]
        if px >= target:
            return px, t, 'target_hit'
        if px <= stop_level:
            return px, t, 'stopped_out'
    spot_close = closing_spot(spot_map)
    if spot_close is not None:
        exit_price = max(0.0, (spot_close - strike) if right == 'C' else (strike - spot_close))
    else:
        exit_price = opt_map[scan_times[-1]] if scan_times else entry_price
    return exit_price, EXIT_TIME, 'eod_flatten'


def stats(pnls):
    n = len(pnls)
    if n == 0:
        return None
    wins = sum(1 for p in pnls if p > 0)
    gp = sum(p for p in pnls if p > 0)
    gl = sum(-p for p in pnls if p < 0)
    cum, peak, maxdd = 0.0, 0.0, 0.0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        maxdd = min(maxdd, cum - peak)
    return {'n': n, 'win%': round(100 * wins / n, 1), 'sum': round(sum(pnls)),
            'avg': round(sum(pnls) / n), 'pf': round(gp / gl, 2) if gl else None,
            'maxdd': round(maxdd), 'worst': round(min(pnls))}


def main():
    entries = [r for r in csv.DictReader(open(ENTRIES_CSV)) if r['entry_price']]
    days = sorted(set(r['day'] for r in entries))
    mid = days[len(days) // 2]
    print(f'{len(entries)} entries, target fixed at +20%, sweeping stop-loss.\n')

    print(f'{"stop":>6} {"n":>4} {"win%":>6} {"sum$":>9} {"avg$":>6} {"pf":>6} {"maxdd$":>9} {"worst$":>8} '
          f'{"n_stop":>7}   {"1st-half":>18} {"2nd-half":>18}')

    # baseline (no stop) for comparison
    for label, stop_pct in [('none', None)] + [(f'{int(p*100)}%', p) for p in STOP_PCTS]:
        pnls_by_day = []
        n_stopped = 0
        for r in entries:
            day, right, strike = r['day'], r['right'], float(r['strike'])
            entry_t, entry_price = r['entry_time'], float(r['entry_price'])
            opt_map = load_option(day, right, strike)
            spot_map = load_spot(day)
            if not opt_map or not spot_map:
                continue
            sp = stop_pct if stop_pct is not None else 1.0  # 100% stop = never triggers before 0
            exit_price, exit_t, reason = simulate(opt_map, spot_map, entry_t, entry_price, strike, right,
                                                   TARGET_MULT, sp)
            if reason == 'stopped_out':
                n_stopped += 1
            pnl = (exit_price - entry_price) * 100 * 3
            pnls_by_day.append((day, pnl))

        all_pnls = [p for _, p in pnls_by_day]
        fh = [p for d, p in pnls_by_day if d <= mid]
        sh = [p for d, p in pnls_by_day if d > mid]
        s, fhs, shs = stats(all_pnls), stats(fh), stats(sh)
        print(f'{label:>6} {s["n"]:>4} {s["win%"]:>5.1f}% {s["sum"]:>9} {s["avg"]:>6} {str(s["pf"]):>6} '
              f'{s["maxdd"]:>9} {s["worst"]:>8} {n_stopped:>7}   n={fhs["n"]:>3} sum={fhs["sum"]:>6} '
              f'pf={fhs["pf"]!s:>5}   n={shs["n"]:>3} sum={shs["sum"]:>6} pf={shs["pf"]!s:>5}')


if __name__ == '__main__':
    main()
