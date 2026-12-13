import json
import statistics
from collections import defaultdict

blend = json.load(open('../blended_portfolio_data.json'))

STRATEGIES = blend['strategies']

# Default live symbol sets per strategy (confirmed from each bot's own env-var default):
#   Range-Fade (FADE_SYMBOLS default):     SPX, QQQ
#   ATR-Momentum (MOM10_SYMBOLS default):  SPX only
#   Iron-Condor (IC_SYMBOLS default):      SPX, QQQ
#   Bull-Put (BULLPUT_SYMBOLS default):    SPX, QQQ  (SPY supported but not in the default set)
DEFAULT_SYMBOLS = {
    'Range-Fade': {'SPX', 'QQQ'},
    'ATR-Momentum': {'SPX'},
    'Iron-Condor': {'SPX', 'QQQ'},
    'Bull-Put': {'SPX'},  # narrowed from SPX+QQQ 2026-11-21: QQQ carried ~3x SPX's own
                           # max drawdown for comparatively little extra profit -- see the
                           # SPX-only vs SPX+QQQ vs all-three comparison done that day.
}

old_trades = blend['trades']
all_trades = [t for t in old_trades if t['symbol'] in DEFAULT_SYMBOLS[t['strategy']]]
all_trades.sort(key=lambda t: (t['day'], t['strategy'], t['symbol']))

print('dropped:', len(old_trades) - len(all_trades), 'trades outside default symbol sets')
for s in STRATEGIES:
    kept = [t for t in all_trades if t['strategy'] == s]
    dropped = [t for t in old_trades if t['strategy'] == s and t['symbol'] not in DEFAULT_SYMBOLS[s]]
    print(f'  {s}: kept {len(kept)}, dropped {len(dropped)} ({ {t["symbol"] for t in dropped} if dropped else "none"})')

days_all = sorted(set(t['day'] for t in all_trades))
window = {'start': days_all[0], 'end': days_all[-1]}
print('n trades:', len(all_trades), 'window', window)

daily_by_strat = {s: defaultdict(float) for s in STRATEGIES}
for t in all_trades:
    daily_by_strat[t['strategy']][t['day']] += t['pnl_dollar']

master_days = days_all


def build_cum_series(strat):
    cum = 0.0
    out = []
    for day in sorted(daily_by_strat[strat].keys()):
        cum += daily_by_strat[strat][day]
        out.append({'day': day, 'cum_dollar': round(cum, 2)})
    return out


cum_series = {s: build_cum_series(s) for s in STRATEGIES}

combined_daily = defaultdict(float)
for s in STRATEGIES:
    for day, v in daily_by_strat[s].items():
        combined_daily[day] += v
combined_days_sorted = sorted(combined_daily.keys())
cum = 0.0
combined_cum_series = []
for day in combined_days_sorted:
    cum += combined_daily[day]
    combined_cum_series.append({'day': day, 'cum_dollar': round(cum, 2)})
cum_series['COMBINED'] = combined_cum_series


def max_drawdown_from_series(series):
    peak = 0.0
    maxdd = 0.0
    for pt in series:
        v = pt['cum_dollar']
        if v > peak:
            peak = v
        dd = v - peak
        if dd < maxdd:
            maxdd = dd
    return round(maxdd, 2)


def summary_for_strategy(strat):
    trades = [t for t in all_trades if t['strategy'] == strat]
    n = len(trades)
    wins = sum(1 for t in trades if t['pnl_dollar'] > 0)
    win_rate = wins / n if n else 0.0
    sum_pnl = sum(t['pnl_dollar'] for t in trades)
    avg_pnl = sum_pnl / n if n else 0.0
    worst = min((t['pnl_dollar'] for t in trades), default=0.0)
    best = max((t['pnl_dollar'] for t in trades), default=0.0)
    mdd = max_drawdown_from_series(cum_series[strat])
    return {'n': n, 'win_rate': win_rate, 'sum_pnl_dollar': round(sum_pnl, 2),
            'avg_pnl_dollar': avg_pnl, 'worst_pnl_dollar': round(worst, 2),
            'best_pnl_dollar': round(best, 2), 'max_drawdown': mdd}


summaries = {s: summary_for_strategy(s) for s in STRATEGIES}

n_total = len(all_trades)
wins_total = sum(1 for t in all_trades if t['pnl_dollar'] > 0)
win_rate_total = wins_total / n_total
sum_pnl_total = sum(t['pnl_dollar'] for t in all_trades)
mdd_combined = max_drawdown_from_series(cum_series['COMBINED'])

prev = 0.0
daily_deltas = []
for pt in cum_series['COMBINED']:
    daily_deltas.append(pt['cum_dollar'] - prev)
    prev = pt['cum_dollar']
best_day_val = max(daily_deltas)
worst_day_val = min(daily_deltas)
best_day_date = cum_series['COMBINED'][daily_deltas.index(best_day_val)]['day']
worst_day_date = cum_series['COMBINED'][daily_deltas.index(worst_day_val)]['day']
n_days = len(daily_deltas)
pct_profitable = sum(1 for d in daily_deltas if d > 0) / n_days
mean_d = statistics.mean(daily_deltas)
std_d = statistics.stdev(daily_deltas)
sharpe_like = mean_d / std_d * (252 ** 0.5)

summaries['COMBINED'] = {
    'n': n_total, 'win_rate': win_rate_total, 'sum_pnl_dollar': round(sum_pnl_total, 2),
    'max_drawdown': mdd_combined, 'best_day': round(best_day_val, 2), 'best_day_date': best_day_date,
    'worst_day': round(worst_day_val, 2), 'worst_day_date': worst_day_date,
    'pct_profitable_days': pct_profitable, 'n_days': n_days, 'sharpe_like': sharpe_like,
}

vectors = {}
for s in STRATEGIES:
    vectors[s] = [daily_by_strat[s].get(d, 0.0) for d in master_days]


def pearson(a, b):
    n = len(a)
    ma = sum(a) / n
    mb = sum(b) / n
    cov = sum((a[i] - ma) * (b[i] - mb) for i in range(n))
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((x - mb) ** 2 for x in b)
    if va == 0 or vb == 0:
        return 0.0
    return cov / (va ** 0.5 * vb ** 0.5)


correlation = {}
for a in STRATEGIES:
    correlation[a] = {}
    for b in STRATEGIES:
        correlation[a][b] = round(pearson(vectors[a], vectors[b]), 3)

months = sorted(set(d[:7] for d in master_days))
monthly = []
for m in months:
    row = {'month': m}
    for s in STRATEGIES:
        row[s] = round(sum(v for d, v in daily_by_strat[s].items() if d.startswith(m)), 2)
    monthly.append(row)

out = {
    'summaries': summaries,
    'cum_series': cum_series,
    'correlation': correlation,
    'monthly': monthly,
    'trades': all_trades,
    'strategies': STRATEGIES,
    'window': window,
}

json.dump(out, open('blended_portfolio_data_defaultsyms.json', 'w'))
print('\nwritten. COMBINED summary:', summaries['COMBINED'])
for s in STRATEGIES:
    print(s, summaries[s])
