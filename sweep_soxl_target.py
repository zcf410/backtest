"""
Sweep the profit-target multiplier for the SOXL opening-range breakout
buy-side strategy. Reuses the entries already determined and cached by
backtest_soxl_fade_buy.py (same day/strike/entry_time/entry_price for
every target -- only the exit scan changes), so this needs no new OWL
calls at all.
"""
import csv
import json
from pathlib import Path
from zoneinfo import ZoneInfo

ENTRIES_CSV = Path('trades_soxl_fade_buy.csv')
SPOT_CACHE_DIR = Path('/tmp/soxl_spot_cache')
OPT_CACHE_DIR = Path('/tmp/soxl_opt_cache')
EXIT_TIME = '15:45'
# These are the multiplier on entry price (1.20 = the original +20% target,
# i.e. exit once the option is worth 1.20x what was paid) -- NOT a fraction
# of entry price. A multiplier <=1.0 would be trivially satisfied at the
# entry bar itself (not a real profit target), which was the bug in the
# first version of this sweep.
TARGETS = [1.10, 1.20, 1.30, 1.50, 1.75, 2.00, 2.50, 3.00, float('inf')]
NY = ZoneInfo('America/New_York')


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def bars_on_day(bars, day):
    from datetime import datetime
    out = {}
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        out[d.strftime('%H:%M')] = b['c']
    return out


def load_spot(day):
    f = SPOT_CACHE_DIR / f'SOXL_{day}.json'
    return bars_on_day(json.loads(f.read_text()), day)


def load_option(day, right, strike):
    key = f'{day}_{right}_{strike}'.replace('.', 'p')
    f = OPT_CACHE_DIR / f'{key}.json'
    if not f.exists():
        return {}
    return bars_on_day(json.loads(f.read_text()), day)


def closing_spot(spot_map):
    candidates = [t for t in spot_map if '15:20' <= t <= '16:10']
    if candidates:
        t = min(candidates, key=lambda tt: abs(_mins(tt) - _mins(EXIT_TIME)))
    elif spot_map:
        t = max(spot_map)
    else:
        return None
    return spot_map[t]


def simulate(opt_map, spot_map, entry_t, entry_price, strike, right, mult):
    target = entry_price * mult
    scan_times = sorted(t for t in opt_map if entry_t <= t <= EXIT_TIME)
    for t in scan_times:
        if opt_map[t] >= target:
            return opt_map[t], t, 'target_hit'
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
            'avg': round(sum(pnls) / n), 'pf': round(gp / gl, 2) if gl else None, 'maxdd': round(maxdd)}


def main():
    entries = [r for r in csv.DictReader(open(ENTRIES_CSV)) if r['entry_price']]
    days = sorted(set(r['day'] for r in entries))
    mid = days[len(days) // 2]

    print(f'{len(entries)} entries loaded.\n')
    print(f'{"target":>8} {"n":>4} {"win%":>6} {"sum$":>8} {"avg$":>6} {"pf":>6} {"maxdd$":>8}   '
          f'{"1st-half":>10} {"2nd-half":>10}')

    for mult in TARGETS:
        label = f'{int(mult*100)}%' if mult != float('inf') else 'no cap'
        pnls_by_day = []
        for r in entries:
            day, right, strike = r['day'], r['right'], float(r['strike'])
            entry_t, entry_price = r['entry_time'], float(r['entry_price'])
            opt_map = load_option(day, right, strike)
            spot_map = load_spot(day)
            if not opt_map or not spot_map:
                continue
            exit_price, exit_t, reason = simulate(opt_map, spot_map, entry_t, entry_price, strike, right, mult)
            pnl = (exit_price - entry_price) * 100
            pnls_by_day.append((day, pnl))

        all_pnls = [p for _, p in pnls_by_day]
        fh = [p for d, p in pnls_by_day if d <= mid]
        sh = [p for d, p in pnls_by_day if d > mid]
        s, fhs, shs = stats(all_pnls), stats(fh), stats(sh)
        print(f'{label:>8} {s["n"]:>4} {s["win%"]:>5.1f}% {s["sum"]:>8} {s["avg"]:>6} {str(s["pf"]):>6} '
              f'{s["maxdd"]:>8}   sum={fhs["sum"]:>6} pf={fhs["pf"]!s:>5}  sum={shs["sum"]:>6} pf={shs["pf"]!s:>5}')


if __name__ == '__main__':
    main()
