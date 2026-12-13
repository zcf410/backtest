"""
Merge November 2026 Range-Fade / ATR-Momentum backtest results (from
fade/backtest_fade_november_v2.py and mom10/backtest_mom10_november.py) into
the master blended_portfolio_data.json, and recompute summaries/cum_series/
correlation/monthly for the whole file. Iron-Condor and Bull-Put rows are
left completely untouched. Aggregation formulas (build_cum_series,
max_drawdown_from_series, summary_from_trades, pearson, sharpe_like) are
copied verbatim from scratch/rebuild_blended_bullput_full.py's own working
pipeline, just applied directly to the full merged trade set (no separate
window_trades/full_bp_trades split needed here -- the current file's Bull-Put
rows already ARE Bull-Put's full history, and this script doesn't touch them).
"""
import json
import statistics
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BLEND_PATH = ROOT / 'blended_portfolio_data.json'

blend = json.load(open(BLEND_PATH))
STRATEGIES = blend['strategies']
old_trades = blend['trades']

# Sanity: no existing November 2026 rows for Range-Fade/ATR-Momentum (would double-count).
existing_nov = [t for t in old_trades if t['strategy'] in ('Range-Fade', 'ATR-Momentum') and t['day'] >= '2026-11-01']
if existing_nov:
    raise SystemExit(f'Refusing to merge: {len(existing_nov)} existing Nov rows already present: {existing_nov[:5]}')

fade_results = json.load(open(ROOT / 'fade' / 'fade_november_trades_v2.json'))
mom_results = json.load(open(ROOT / 'mom10' / 'mom10_november_trades.json'))

new_fade_trades = [
    {'day': r['day'], 'strategy': 'Range-Fade', 'symbol': 'SPX', 'pnl_dollar': r['pnl_dollar']}
    for r in fade_results if r['status'] == 'traded'
]
new_mom_trades = [
    {'day': r['day'], 'strategy': 'ATR-Momentum', 'symbol': 'SPX', 'pnl_dollar': r['pnl_dollar']}
    for r in mom_results if r['status'] == 'traded'
]
print(f'New Range-Fade trades: {len(new_fade_trades)}, sum=${sum(t["pnl_dollar"] for t in new_fade_trades):+.2f}')
print(f'New ATR-Momentum trades: {len(new_mom_trades)}, sum=${sum(t["pnl_dollar"] for t in new_mom_trades):+.2f}')

all_trades = old_trades + new_fade_trades + new_mom_trades
all_trades.sort(key=lambda t: (t['day'], t['strategy'], t['symbol']))

days_all = sorted(set(t['day'] for t in all_trades))
window = {'start': days_all[0], 'end': days_all[-1]}

daily_by_strat = {s: defaultdict(float) for s in STRATEGIES}
for t in all_trades:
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


summaries = {s: summary_from_trades([t for t in all_trades if t['strategy'] == s], cum_series[s])
             for s in STRATEGIES}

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

out = {
    'summaries': summaries,
    'cum_series': cum_series,
    'correlation': correlation,
    'monthly': monthly,
    'trades': all_trades,
    'strategies': STRATEGIES,
    'window': window,
    'note': (blend.get('note', '') + ' | 2026-12-01: merged November 2026 Range-Fade and ATR-Momentum '
             'backtests (fade/backtest_fade_november_v2.py, mom10/backtest_mom10_november.py), both using '
             "OWL historical bars/options data, both SPX-only (matching live FADE_SYMBOLS/MOM10_SYMBOLS). "
             'Known data gaps (reported as skips, not $0 trades): ATR-Momentum 2026-11-12 (OWL SPX 1-min '
             'feed has a hard stop at 10:02 ET that day, so the signal\'s 10:03 bar is unavailable). '
             'Range-Fade MIN_CREDIT=$0.10 gate correctly enforced with continuous re-polling through the '
             'session (fixes the superseded fade/backtest_fade_november.py, which entered trades on '
             '2026-11-06/2026-11-09 at credit well below that floor) -- 2026-11-06 never cleared $0.10 and '
             'is correctly a non-trade day.'),
}

json.dump(out, open(BLEND_PATH, 'w'), indent=None)
print('\nWritten.')
print('COMBINED:', json.dumps(summaries['COMBINED'], indent=2))
print('Range-Fade:', json.dumps(summaries['Range-Fade'], indent=2))
print('ATR-Momentum:', json.dumps(summaries['ATR-Momentum'], indent=2))
print('window:', window)
