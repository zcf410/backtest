"""
Builds ic_delta010_data.json / ic_delta010_monthly.json for the "IC Delta
0.10" report -- same strategy as the main IC (SPX: real-GEX checkpoint-
escalation entry; QQQ: fixed entry; both 50pt/10pt wings; zero-out/EOD exit)
with delta 0.10 instead of 0.15, fixed across the whole history (not tiered/
dynamic -- those were tested and rejected, see scratch/ic_dynamic_delta.py).

Anchor time moved 10:00 -> 10:30 (2026-12-11): SPX's GEX checkpoints are now
10:30/11:00/11:30/12:00/12:30 (was 10:00-12:00) and QQQ's fixed entry is now
10:30 (was 10:00) -- same shift applied to the live bot (live/ic/trade_ic.py).
Full-history real-GEX backtest of this exact logic, just shifted 30min later,
came out strictly better for SPX on every metric: n=375 (was 402), win=91.7%
(was 88.3%), sum$=$62,336 (was $55,986), worst=-$4,547 (was -$4,718), PF=3.23
(was 2.24). QQQ is close to flat (sum$ $6,469 vs $6,984, worst -$1,171 vs
-$1,002). See scratch/sweep_1030_escalation_realgex.py.

Source: scratch/sweep_1030_escalation_realgex.csv -- local-DB history only
(2024-10-16 to 2026-10-23). Does NOT yet include November 2026 at the new
10:30 anchor (the November extension in the prior 10:00-anchored version was
fetched fresh via OWL and hasn't been rerun at 10:30) -- so this version's
date range is shorter than the previous report's. One row (2026-07-17 SPX)
had NaN P&L from a known price-lookup artifact in the 10:00-anchored data;
not yet confirmed present/absent here, dropped defensively the same way if so.

Run from inside this directory: python3 build_ic_delta010.py
"""
import json
import math
import pandas as pd
import numpy as np
from datetime import date

WIDTH = {'SPX': 50.0, 'QQQ': 10.0}

df = pd.read_csv('../scratch/sweep_1030_escalation_realgex.csv')
before = len(df)
df = df.dropna(subset=['net_credit', 'exit_val', 'pnl_dollar', 'pnl_pct'])
print('dropped', before - len(df), 'NaN row(s) (known 2026-07-17 SPX price-lookup artifact)')


def recompute_summary(d):
    n = len(d)
    pnl_pct = d.pnl_pct.values
    pnl_dollar = d.pnl_dollar.values
    wins_d = pnl_dollar[pnl_dollar > 0]
    losses_d = pnl_dollar[pnl_dollar <= 0]
    gross_profit, gross_loss = wins_d.sum(), -losses_d.sum()
    mean_d = pnl_dollar.mean()
    var_d = ((pnl_dollar - mean_d) ** 2).sum() / (n - 1)
    stderr_d = math.sqrt(var_d / n)
    t_stat = mean_d / stderr_d if stderr_d > 0 else float('inf')
    return {
        'n': n, 'win_rate': (pnl_dollar > 0).mean(), 'hit_rate': d.hit_target.mean(),
        'avg_pnl': pnl_pct.mean() / 100, 'median_pnl': float(np.median(pnl_pct)) / 100,
        'worst_pnl': float(pnl_pct.min()) / 100, 'best_pnl': float(pnl_pct.max()) / 100,
        'sum_pnl': float(pnl_pct.sum()) / 100, 'avg_pnl_dollar': mean_d,
        'median_pnl_dollar': float(np.median(pnl_dollar)), 'worst_pnl_dollar': float(pnl_dollar.min()),
        'best_pnl_dollar': float(pnl_dollar.max()), 'sum_pnl_dollar': float(pnl_dollar.sum()),
        'avg_credit_dollar': float(d.net_credit.sum()) / n * 100,
        'avg_win_dollar': float(wins_d.mean()) if len(wins_d) else 0.0,
        'avg_loss_dollar': float(-losses_d.mean()) if len(losses_d) else 0.0,
        'gross_profit_dollar': float(gross_profit), 'gross_loss_dollar': float(gross_loss),
        'profit_factor': float(gross_profit / gross_loss) if gross_loss else float('inf'),
        't_stat': float(t_stat),
    }


summaries = {}
for sym in ('SPX', 'QQQ'):
    d = df[df.symbol == sym]
    s = recompute_summary(d)
    cap = WIDTH[sym] * 100
    s['required_capital'] = cap
    s['return_on_capital_pct'] = s['sum_pnl_dollar'] / cap * 100
    summaries[sym] = s

days_all = sorted(df.day.unique())
d0, d1 = date.fromisoformat(days_all[0]), date.fromisoformat(days_all[-1])
years = (d1 - d0).days / 365.0
for sym in ('SPX', 'QQQ'):
    summaries[sym]['annualized_return_on_capital_pct'] = summaries[sym]['return_on_capital_pct'] / years

cum_series = {}
for sym in ('SPX', 'QQQ'):
    d = df[df.symbol == sym].sort_values('day')
    cum, cum_dollar, series = 0.0, 0.0, []
    for _, row in d.iterrows():
        cum += row['pnl_pct'] / 100
        cum_dollar += row['pnl_dollar']
        series.append({'day': row['day'], 'cum': cum, 'cum_dollar': cum_dollar})
    cum_series[sym] = series

monthly = {}
for sym in ('SPX', 'QQQ'):
    d = df[df.symbol == sym].copy()
    d['month'] = d.day.str[:7]
    rows = []
    for m, g in d.groupby('month'):
        rows.append({'month': m, 'n': len(g), 'wins': int((g.pnl_dollar > 0).sum()),
                     'sum_pnl': float(g.pnl_pct.sum()) / 100, 'sum_dollar': float(g.pnl_dollar.sum()),
                     'win_rate': float((g.pnl_dollar > 0).mean())})
    monthly[sym] = sorted(rows, key=lambda r: r['month'])

trades = df[['day', 'symbol', 'spot', 'EM_pct', 'short_call', 'long_call', 'short_put', 'long_put',
             'net_credit', 'pnl_pct', 'pnl_dollar', 'hit_target']].copy()
out = {'summaries': summaries, 'cum_series': cum_series,
       'trades': json.loads(trades.replace({np.nan: None}).to_json(orient='records')),
       'backtest_years': years}
json.dump(out, open('ic_delta010_data.json', 'w'), allow_nan=False)
json.dump(monthly, open('ic_delta010_monthly.json', 'w'), allow_nan=False)

print('years', round(years, 2), 'range', days_all[0], days_all[-1])
for sym in ('SPX', 'QQQ'):
    s = summaries[sym]
    print(sym, 'n=', s['n'], 'win=', round(s['win_rate'] * 100, 1), 'sum$=', round(s['sum_pnl_dollar']),
          'PF=', round(s['profit_factor'], 2), 'ann=', round(s['annualized_return_on_capital_pct']), '%/yr')
