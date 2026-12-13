"""
Merge the Nov-2026 OWL-synthetic extension (scratch/ic_combined_extend_nov.json,
produced by scratch/ic_combined_extend_nov.py) into ic_combined/ic_combined_data.json
-- the delta-0.10 pipeline that is the literal, verified source of
blended_portfolio_data.json's Iron-Condor trades (both sleeves, same schema as
ic_combined/build_ic_combined.py produces). Recomputes every derived stat exactly
the way build_ic_combined.py does, so the merged file is structurally identical to
what a from-scratch rerun of the whole pipeline would produce.

2026-11-27 is intentionally incomplete here (main_qqq/overlay SPX/overlay QQQ all
hit OWL data gaps during this extension run -- see scratch/ic_combined_extend_nov.json's
"skipped" list) -- that specific day's real P&L is independently covered by the
LIVE ledger reconstruction (live_trades_blend_data.json), so no estimate is forced
into the backtest for it.
"""
import json
import math
from datetime import date
from statistics import median

SOURCE_FILE = '../ic_combined/ic_combined_data.json'
EXTEND_FILE = 'ic_combined_extend_nov.json'
TARGET_FILE = '../ic_combined/ic_combined_data.json'
WIDTH = {'SPX': 50.0, 'QQQ': 10.0}

base = json.load(open(SOURCE_FILE))
old_trades = base['trades']
print('old trades:', len(old_trades), 'range', min(t['day'] for t in old_trades), '..', max(t['day'] for t in old_trades))

ext = json.load(open(EXTEND_FILE))
KEEP = ['day', 'symbol', 'spot', 'EM_pct', 'short_call', 'long_call', 'short_put', 'long_put',
        'net_credit', 'pnl_pct', 'pnl_dollar', 'hit_target']


def clean(r, strategy):
    out = {k: r.get(k) for k in KEEP}
    out['strategy'] = strategy
    return out


new_rows = []
for r in ext['results']['main_spx']:
    new_rows.append(clean(r, 'ic_main'))
for r in ext['results']['main_qqq']:
    new_rows.append(clean(r, 'ic_main'))
for r in ext['results']['overlay']:
    new_rows.append(clean(r, 'overlay_1300'))

print('new rows:', len(new_rows))

existing_keys = set((t['day'], t['symbol'], t['strategy']) for t in old_trades)
dupes = [r for r in new_rows if (r['day'], r['symbol'], r['strategy']) in existing_keys]
assert not dupes, f'overlap with existing trades: {dupes}'

all_trades = old_trades + new_rows
all_trades.sort(key=lambda t: (t['day'], t['symbol'], t['strategy']))
print('combined trades:', len(all_trades), 'range', all_trades[0]['day'], '..', all_trades[-1]['day'])


def recompute_summary(sym_trades):
    n = len(sym_trades)
    pnl_pct = [t['pnl_pct'] for t in sym_trades]
    pnl_dollar = [t['pnl_dollar'] for t in sym_trades]
    wins_d = [p for p in pnl_dollar if p > 0]
    losses_d = [p for p in pnl_dollar if p <= 0]
    gross_profit = sum(wins_d)
    gross_loss = -sum(losses_d)
    mean_d = sum(pnl_dollar) / n
    var_d = sum((p - mean_d) ** 2 for p in pnl_dollar) / (n - 1)
    stderr_d = math.sqrt(var_d / n)
    t_stat = mean_d / stderr_d if stderr_d > 0 else float('inf')
    return {
        'n': n, 'win_rate': sum(1 for p in pnl_dollar if p > 0) / n,
        'hit_rate': sum(1 for t in sym_trades if t['hit_target']) / n,
        'avg_pnl': sum(pnl_pct) / n / 100, 'median_pnl': median(pnl_pct) / 100,
        'worst_pnl': min(pnl_pct) / 100, 'best_pnl': max(pnl_pct) / 100,
        'sum_pnl': sum(pnl_pct) / 100, 'avg_pnl_dollar': mean_d,
        'median_pnl_dollar': median(pnl_dollar), 'worst_pnl_dollar': min(pnl_dollar),
        'best_pnl_dollar': max(pnl_dollar), 'sum_pnl_dollar': sum(pnl_dollar),
        'avg_credit_dollar': sum(t['net_credit'] for t in sym_trades) / n * 100,
        'avg_win_dollar': (sum(wins_d) / len(wins_d)) if wins_d else 0.0,
        'avg_loss_dollar': (-sum(losses_d) / len(losses_d)) if losses_d else 0.0,
        'gross_profit_dollar': gross_profit, 'gross_loss_dollar': gross_loss,
        'profit_factor': (gross_profit / gross_loss) if gross_loss else float('inf'),
        't_stat': t_stat,
    }


summaries = {}
for sym in ('SPX', 'QQQ'):
    sym_trades = [t for t in all_trades if t['symbol'] == sym]
    s = recompute_summary(sym_trades)
    cap = WIDTH[sym] * 100 * 2
    s['required_capital'] = cap
    s['return_on_capital_pct'] = s['sum_pnl_dollar'] / cap * 100
    summaries[sym] = s

days_all = sorted(set(t['day'] for t in all_trades))
d0, d1 = date.fromisoformat(days_all[0]), date.fromisoformat(days_all[-1])
years = (d1 - d0).days / 365.0
for sym in ('SPX', 'QQQ'):
    summaries[sym]['annualized_return_on_capital_pct'] = summaries[sym]['return_on_capital_pct'] / years

cum_series = {}
for sym in ('SPX', 'QQQ'):
    sym_trades = sorted([t for t in all_trades if t['symbol'] == sym], key=lambda t: t['day'])
    by_day = {}
    for t in sym_trades:
        by_day.setdefault(t['day'], {'pnl_pct': 0.0, 'pnl_dollar': 0.0})
        by_day[t['day']]['pnl_pct'] += t['pnl_pct']
        by_day[t['day']]['pnl_dollar'] += t['pnl_dollar']
    cum, cum_dollar, series = 0.0, 0.0, []
    for day in sorted(by_day.keys()):
        cum += by_day[day]['pnl_pct'] / 100
        cum_dollar += by_day[day]['pnl_dollar']
        series.append({'day': day, 'cum': cum, 'cum_dollar': cum_dollar})
    cum_series[sym] = series

base['trades'] = all_trades
base['summaries'] = summaries
base['cum_series'] = cum_series
base['backtest_years'] = years

json.dump(base, open(TARGET_FILE, 'w'), allow_nan=False)
print('wrote', TARGET_FILE)
for sym in ('SPX', 'QQQ'):
    s = summaries[sym]
    print(f"{sym}: n={s['n']} win={s['win_rate']*100:.1f}% sum$={s['sum_pnl_dollar']:+.0f} "
          f"PF={s['profit_factor']:.2f} ann={s['annualized_return_on_capital_pct']:.0f}%/yr")

# monthly (for ic_combined_monthly.json)
monthly = {}
for sym in ('SPX', 'QQQ'):
    sym_trades = sorted([t for t in all_trades if t['symbol'] == sym], key=lambda t: t['day'])
    by_month = {}
    for t in sym_trades:
        by_month.setdefault(t['day'][:7], []).append(t)
    rows = []
    for m in sorted(by_month):
        ts = by_month[m]
        rows.append({'month': m, 'n': len(ts), 'wins': sum(1 for t in ts if t['pnl_dollar'] > 0),
                     'sum_pnl': sum(t['pnl_pct'] for t in ts) / 100, 'sum_dollar': sum(t['pnl_dollar'] for t in ts),
                     'win_rate': sum(1 for t in ts if t['pnl_dollar'] > 0) / len(ts)})
    monthly[sym] = rows
json.dump(monthly, open('../ic_combined/ic_combined_monthly.json', 'w'), allow_nan=False)
print('wrote ../ic_combined/ic_combined_monthly.json')

# November 2026 breakdown specifically, for the comparison report
nov = [t for t in all_trades if t['day'].startswith('2026-11')]
print('\n--- November 2026 backtest breakdown ---')
for sym in ('SPX', 'QQQ'):
    for strat in ('ic_main', 'overlay_1300'):
        sub = [t for t in nov if t['symbol'] == sym and t['strategy'] == strat]
        if sub:
            n = len(sub)
            wins = sum(1 for t in sub if t['pnl_dollar'] > 0)
            tot = sum(t['pnl_dollar'] for t in sub)
            print(f'{sym} {strat}: n={n} win={wins/n*100:.1f}% sum$={tot:+.2f}')
tot_nov = sum(t['pnl_dollar'] for t in nov)
n_nov = len(nov)
wins_nov = sum(1 for t in nov if t['pnl_dollar'] > 0)
print(f'NOV TOTAL (both symbols, both sleeves): n={n_nov} win={wins_nov/n_nov*100:.1f}% sum$={tot_nov:+.2f}')
