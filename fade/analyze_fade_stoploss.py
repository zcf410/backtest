import csv
from collections import defaultdict

rows = list(csv.DictReader(open('trades_fade_stoploss.csv')))
for r in rows:
    r['pnl_dollar'] = float(r['pnl_dollar'])

days = sorted(set(r['day'] for r in rows))
mid = days[len(days) // 2]

by_key = defaultdict(list)
for r in rows:
    by_key[(r['mult'], r['symbol'])].append(r)
    by_key[(r['mult'], 'ALL')].append(r)


def stats(rs):
    n = len(rs)
    pnls = [r['pnl_dollar'] for r in rs]
    wins = sum(1 for p in pnls if p > 0)
    cum, peak, max_dd = 0.0, 0.0, 0.0
    for r in sorted(rs, key=lambda x: x['day']):
        cum += r['pnl_dollar']
        peak = max(peak, cum)
        max_dd = min(max_dd, cum - peak)
    n_stopped = sum(1 for r in rs if r['exit_reason'] == 'stopped_out')
    gross_profit = sum(p for p in pnls if p > 0)
    gross_loss = sum(-p for p in pnls if p < 0)
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else float('inf')
    return {'n': n, 'win_rate': wins / n * 100 if n else 0, 'sum': sum(pnls),
            'avg': sum(pnls) / n if n else 0, 'worst': min(pnls) if pnls else 0,
            'best': max(pnls) if pnls else 0, 'max_dd': max_dd, 'n_stopped': n_stopped,
            'gross_profit': gross_profit, 'gross_loss': gross_loss, 'profit_factor': profit_factor}


print(f'{"mult":>9} {"sym":>4} {"n":>4} {"stop#":>6} {"win%":>6} {"sum$":>9} {"avg$":>7} '
      f'{"worst$":>8} {"maxdd$":>9} {"PF":>6}   {"1st-half":>9} {"2nd-half":>9}')
for mult in ['baseline', '3.0', '4.0', '5.0']:
    for sym in ['SPX', 'QQQ', 'ALL']:
        rs = by_key[(mult, sym)]
        s = stats(rs)
        fh = stats([r for r in rs if r['day'] <= mid])
        sh = stats([r for r in rs if r['day'] > mid])
        pf_str = f'{s["profit_factor"]:.2f}' if s["profit_factor"] != float('inf') else 'inf'
        print(f'{mult:>9} {sym:>4} {s["n"]:>4} {s["n_stopped"]:>6} {s["win_rate"]:>5.1f}% {s["sum"]:>9.0f} '
              f'{s["avg"]:>7.0f} {s["worst"]:>8.0f} {s["max_dd"]:>9.0f} {pf_str:>6}   '
              f'{fh["sum"]:>9.0f} {sh["sum"]:>9.0f}')
    print()
