"""
Aggregate trades_fade_creditwait.csv: per (mult, symbol) performance, plus a
split-half chronological robustness check (first half of dates vs second
half) against baseline (mult=1.0, i.e. the original immediate-entry rule)
-- this project's standard bar for accepting an "improvement" as real.
"""
import csv
from collections import defaultdict

rows = list(csv.DictReader(open('trades_fade_creditwait.csv')))
triggered = [r for r in rows if r['triggered'] == 'True']
for r in triggered:
    r['pnl_dollar'] = float(r['pnl_dollar'])

days = sorted(set(r['day'] for r in rows))
mid = days[len(days) // 2]

by_mult = defaultdict(list)
for r in triggered:
    by_mult[r['mult']].append(r)


def stats(rs):
    n = len(rs)
    if n == 0:
        return {'n': 0, 'win_rate': 0, 'sum': 0, 'avg': 0}
    pnls = [r['pnl_dollar'] for r in rs]
    wins = sum(1 for p in pnls if p > 0)
    return {'n': n, 'win_rate': wins / n * 100, 'sum': sum(pnls), 'avg': sum(pnls) / n}


print(f'{"mult":>5} {"sym":>4} {"n":>5} {"win%":>7} {"sum$":>10} {"avg$":>8}   '
      f'{"1st-half sum$":>14} {"2nd-half sum$":>14}')
for mult in ['1.0', '2.0', '3.0', '4.0', '5.0']:
    for sym in ['SPX', 'QQQ', 'ALL']:
        rs = by_mult[mult] if sym == 'ALL' else [r for r in by_mult[mult] if r['symbol'] == sym]
        s = stats(rs)
        first_half = stats([r for r in rs if r['day'] <= mid])
        second_half = stats([r for r in rs if r['day'] > mid])
        print(f'{mult:>5} {sym:>4} {s["n"]:>5} {s["win_rate"]:>6.1f}% {s["sum"]:>10.0f} {s["avg"]:>8.0f}   '
              f'{first_half["sum"]:>14.0f} {second_half["sum"]:>14.0f}')
    print()
