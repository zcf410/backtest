"""
Builds ic_combined_data.json / ic_combined_monthly.json / ic_combined_sleeve.json
for the "IC Combined" report -- Sleeve A (main 10:00 GEX-gated 4-leg IC, delta
0.10, from ../scratch/ic_delta010_fixed.csv) overlaid with Sleeve B (13:00
single-side delta-0.10 credit spread, direction by spot vs 9:30 open, SPX
GEX-gated at 13:00 -- see ../scratch/ic_afternoon_delta010_gex.py). Both
sleeves were switched from delta 0.15 to delta 0.10 to match the live bot's
current config (see trade_ic.py / the "IC Delta 0.10" report).

2025-04-09 is excluded from Sleeve B: the same thin-liquidity far-wings
outlier day already excluded project-wide from the width-grid analysis (see
ic_report.html's dek) -- it produced a single outsized SPX trade at delta
0.15 that would have dominated every aggregate stat below; still excluded
here for consistency even though its exact magnitude differs at delta 0.10.

Run from inside this directory: python3 build_ic_combined.py
Then substitute the three JSON files into ic_combined_report.html's
<script id="final-data">/<script id="monthly-data">/<script id="sleeve-data">
tags (see the one-off substitution done when this report was first built --
not re-automated here since the report is otherwise hand-written HTML/JS).
"""
import json
import math
import pandas as pd
import numpy as np
from datetime import date
from statistics import median

WIDTH = {'SPX': 50.0, 'QQQ': 10.0}
OUTLIER_DAY = '2025-04-09'

cur = pd.read_csv('../scratch/ic_delta010_fixed.csv').dropna(subset=['net_credit', 'exit_val', 'pnl_dollar', 'pnl_pct'])
cur['strategy'] = 'ic_main'

ov = pd.read_csv('../scratch/ic_afternoon_delta010_gex.csv')
ov['strategy'] = 'overlay_1300'
ov = ov[ov.day != OUTLIER_DAY]
for col in ['short_call', 'long_call', 'short_put', 'long_put']:
    ov[col] = ov[col].astype(float)

keep_cols = ['day', 'symbol', 'spot', 'EM_pct', 'short_call', 'long_call', 'short_put', 'long_put',
             'net_credit', 'pnl_pct', 'pnl_dollar', 'hit_target', 'strategy']
cur2 = cur[keep_cols].copy()
ov2 = ov.rename(columns={'em_pct': 'EM_pct'})[keep_cols].copy()

all_trades = pd.concat([cur2, ov2], ignore_index=True).sort_values(['day', 'symbol']).reset_index(drop=True)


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
    d = all_trades[all_trades.symbol == sym]
    s = recompute_summary(d)
    cap = WIDTH[sym] * 100 * 2  # both sleeves can be open the same day -> 2x a single sleeve's margin
    s['required_capital'] = cap
    s['return_on_capital_pct'] = s['sum_pnl_dollar'] / cap * 100
    summaries[sym] = s

days_all = sorted(all_trades.day.unique())
d0, d1 = date.fromisoformat(days_all[0]), date.fromisoformat(days_all[-1])
years = (d1 - d0).days / 365.0
for sym in ('SPX', 'QQQ'):
    summaries[sym]['annualized_return_on_capital_pct'] = summaries[sym]['return_on_capital_pct'] / years

cum_series = {}
for sym in ('SPX', 'QQQ'):
    d = all_trades[all_trades.symbol == sym].sort_values('day')
    by_day = d.groupby('day').agg(pnl_pct=('pnl_pct', 'sum'), pnl_dollar=('pnl_dollar', 'sum')).reset_index()
    cum, cum_dollar, series = 0.0, 0.0, []
    for _, row in by_day.iterrows():
        cum += row['pnl_pct'] / 100
        cum_dollar += row['pnl_dollar']
        series.append({'day': row['day'], 'cum': cum, 'cum_dollar': cum_dollar})
    cum_series[sym] = series

monthly = {}
for sym in ('SPX', 'QQQ'):
    d = all_trades[all_trades.symbol == sym].copy()
    d['month'] = d.day.str[:7]
    rows = []
    for m, g in d.groupby('month'):
        rows.append({'month': m, 'n': len(g), 'wins': int((g.pnl_dollar > 0).sum()),
                     'sum_pnl': float(g.pnl_pct.sum()) / 100, 'sum_dollar': float(g.pnl_dollar.sum()),
                     'win_rate': float((g.pnl_dollar > 0).mean())})
    monthly[sym] = sorted(rows, key=lambda r: r['month'])

sleeve = {}
for sym in ('SPX', 'QQQ'):
    sleeve[sym] = {}
    for key, sub in [('ic_main', all_trades[(all_trades.symbol == sym) & (all_trades.strategy == 'ic_main')]),
                      ('overlay_1300', all_trades[(all_trades.symbol == sym) & (all_trades.strategy == 'overlay_1300')]),
                      ('combined', all_trades[all_trades.symbol == sym])]:
        gp = sub.pnl_dollar[sub.pnl_dollar > 0].sum()
        gl = -sub.pnl_dollar[sub.pnl_dollar <= 0].sum()
        pf = (gp / gl) if gl else None
        sleeve[sym][key] = {'n': int(len(sub)), 'win_rate': float((sub.pnl_dollar > 0).mean()),
                             'sum_dollar': float(sub.pnl_dollar.sum()),
                             'pf': float(pf) if pf is not None else None, 'worst': float(sub.pnl_dollar.min())}

json.dump({'summaries': summaries, 'cum_series': cum_series,
           'trades': json.loads(all_trades.replace({np.nan: None}).to_json(orient='records')),
           'backtest_years': years}, open('ic_combined_data.json', 'w'), allow_nan=False)
json.dump(monthly, open('ic_combined_monthly.json', 'w'), allow_nan=False)
json.dump(sleeve, open('ic_combined_sleeve.json', 'w'), allow_nan=False)

print('years', round(years, 2), 'range', days_all[0], days_all[-1])
for sym in ('SPX', 'QQQ'):
    s = summaries[sym]
    print(sym, 'n=', s['n'], 'win=', round(s['win_rate'] * 100, 1), 'sum$=', round(s['sum_pnl_dollar']),
          'PF=', round(s['profit_factor'], 2), 'ann=', round(s['annualized_return_on_capital_pct']), '%/yr')
