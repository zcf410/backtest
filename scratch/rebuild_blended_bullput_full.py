import csv
import json
import statistics
from collections import defaultdict

blend = json.load(open('../blended_portfolio_data.json'))
STRATEGIES = blend['strategies']

DEFAULT_SYMBOLS = {
    'Range-Fade': {'SPX', 'QQQ'},
    'ATR-Momentum': {'SPX'},
    'Iron-Condor': {'SPX', 'QQQ'},
    'Bull-Put': {'SPX'},
}

old_trades = blend['trades']
# window_trades: the SAME shared-window, default-symbols trade set as before -- used ONLY for
# the cross-strategy COMBINED/correlation math, which needs every strategy measured over the
# identical date range (Range-Fade/ATR-Momentum/Iron-Condor have no backtest data before
# 2024-10-16, so extending Bull-Put's own window into that gap would make "low correlation"
# an artifact of 3 strategies reading flat $0 for years, not real diversification).
window_trades = [t for t in old_trades if t['symbol'] in DEFAULT_SYMBOLS[t['strategy']]]
window_trades.sort(key=lambda t: (t['day'], t['strategy'], t['symbol']))

days_all = sorted(set(t['day'] for t in window_trades))
window = {'start': days_all[0], 'end': days_all[-1]}

daily_by_strat = {s: defaultdict(float) for s in STRATEGIES}
for t in window_trades:
    daily_by_strat[t['strategy']][t['day']] += t['pnl_dollar']

master_days = days_all


def build_cum_series(daily):
    cum = 0.0
    out = []
    for day in sorted(daily.keys()):
        cum += daily[day]
        out.append({'day': day, 'cum_dollar': round(cum, 2)})
    return out


cum_series = {s: build_cum_series(daily_by_strat[s]) for s in STRATEGIES}

combined_daily = defaultdict(float)
for s in STRATEGIES:
    for day, v in daily_by_strat[s].items():
        combined_daily[day] += v
cum = 0.0
combined_cum_series = []
for day in sorted(combined_daily.keys()):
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


def summary_from_trades(trades, cum_s):
    n = len(trades)
    wins = sum(1 for t in trades if t['pnl_dollar'] > 0)
    win_rate = wins / n if n else 0.0
    sum_pnl = sum(t['pnl_dollar'] for t in trades)
    avg_pnl = sum_pnl / n if n else 0.0
    worst = min((t['pnl_dollar'] for t in trades), default=0.0)
    best = max((t['pnl_dollar'] for t in trades), default=0.0)
    mdd = max_drawdown_from_series(cum_s)
    return {'n': n, 'win_rate': win_rate, 'sum_pnl_dollar': round(sum_pnl, 2),
            'avg_pnl_dollar': avg_pnl, 'worst_pnl_dollar': round(worst, 2),
            'best_pnl_dollar': round(best, 2), 'max_drawdown': mdd}


summaries = {s: summary_from_trades([t for t in window_trades if t['strategy'] == s], cum_series[s])
             for s in STRATEGIES}

n_total = len(window_trades)
wins_total = sum(1 for t in window_trades if t['pnl_dollar'] > 0)
win_rate_total = wins_total / n_total
sum_pnl_total = sum(t['pnl_dollar'] for t in window_trades)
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

vectors = {s: [daily_by_strat[s].get(d, 0.0) for d in master_days] for s in STRATEGIES}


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


correlation = {a: {b: round(pearson(vectors[a], vectors[b]), 3) for b in STRATEGIES} for a in STRATEGIES}

months = sorted(set(d[:7] for d in master_days))
monthly = [{'month': m, **{s: round(sum(v for d, v in daily_by_strat[s].items() if d.startswith(m)), 2)
                            for s in STRATEGIES}} for m in months]

# --- Now override Bull-Put with its FULL corrected history (n=88, 2019-2026), not just the
# shared-window 36-trade subset -- this is Bull-Put's own standalone scorecard/ledger/equity
# curve, independent of what window the other 3 strategies happen to have data for. Reusing
# the DEFAULT_SYMBOLS/SPX-only decision from 2026-11-21.
full_bp_trades = []
with open('../credit_spread/trades_spx.csv') as f:
    for row in csv.DictReader(f):
        full_bp_trades.append({
            'day': row['exit_date'], 'strategy': 'Bull-Put', 'symbol': 'SPX',
            'pnl_dollar': round(float(row['pnl_total']), 2),
        })
full_bp_trades.sort(key=lambda t: t['day'])

bp_daily = defaultdict(float)
for t in full_bp_trades:
    bp_daily[t['day']] += t['pnl_dollar']
bp_cum_series = build_cum_series(bp_daily)
cum_series['Bull-Put'] = bp_cum_series
summaries['Bull-Put'] = summary_from_trades(full_bp_trades, bp_cum_series)

bp_months = sorted(set(d[:7] for d in bp_daily.keys()))
monthly_by_month = {row['month']: row for row in monthly}
for m in bp_months:
    val = round(sum(v for d, v in bp_daily.items() if d.startswith(m)), 2)
    if m in monthly_by_month:
        monthly_by_month[m]['Bull-Put'] = val
    else:
        monthly_by_month[m] = {'month': m, **{s: 0.0 for s in STRATEGIES}, 'Bull-Put': val}
monthly = [monthly_by_month[m] for m in sorted(monthly_by_month.keys())]

all_trades_out = [t for t in window_trades if t['strategy'] != 'Bull-Put'] + full_bp_trades
all_trades_out.sort(key=lambda t: (t['day'], t['strategy'], t['symbol']))

out = {
    'summaries': summaries,
    'cum_series': cum_series,
    'correlation': correlation,
    'monthly': monthly,
    'trades': all_trades_out,
    'strategies': STRATEGIES,
    'window': window,
    'note': ('Bull-Put\'s own scorecard/ledger/equity-curve use its full corrected history '
             '(n=88, 2019-2026) -- wider than the other 3 strategies\' own backtest window '
             '(2024-10-16 on). The COMBINED/correlation figures stay scoped to that shared '
             'window only (using Bull-Put\'s 36 trades within it, unchanged from before) so '
             'cross-strategy diversification isn\'t artificially inflated by years where 3 of '
             '4 strategies simply have no data.'),
}

json.dump(out, open('blended_portfolio_data_defaultsyms.json', 'w'))
print('written. Bull-Put standalone:', summaries['Bull-Put'])
print('COMBINED (unchanged):', summaries['COMBINED'])
