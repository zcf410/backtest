"""
Builds ic13_data.json / ic13_monthly.json for the "IC 13" report -- what the
strategy would look like running ONLY the 13:00 overlay sleeve (single-side
2-leg credit spread, direction by spot-vs-9:30-open, delta 0.10, 50pt/10pt
wings, zero-out/EOD exit), with NO GEX filter (matching the live bot's
current config -- the SPX GEX gate on this sleeve was tested and found to be
a net drag, see ic_combined's "GEX off" comparison, and was removed from
trade_ic.py's try_enter_overlay on 2026-11-24).

Sources:
  SPX: ../scratch/ic_spx_nogex_overlay_delta010.csv (no-GEX rerun)
  QQQ: ../scratch/ic_afternoon_delta010_gex.csv, QQQ rows only (QQQ was never
       GEX-gated on this sleeve, so these rows are already the no-GEX result)
2025-04-09 excluded from both (thin-liquidity far-wings outlier day, excluded
project-wide -- see ic_report.html's dek).

Run from inside this directory: python3 build_ic13.py
"""
import json
import math
import pandas as pd
import numpy as np
from datetime import date

WIDTH = {'SPX': 50.0, 'QQQ': 10.0}
OUTLIER_DAY = '2025-04-09'

spx = pd.read_csv('../scratch/ic_spx_nogex_overlay_delta010.csv')
qqq = pd.read_csv('../scratch/ic_afternoon_delta010_gex.csv')
qqq = qqq[qqq.symbol == 'QQQ']

df = pd.concat([spx, qqq], ignore_index=True)
df = df[df.day != OUTLIER_DAY]
before = len(df)
df = df.dropna(subset=['net_credit', 'exit_val', 'pnl_dollar', 'pnl_pct'])
print('dropped', before - len(df), 'NaN row(s) (known 2026-07-17 SPX price-lookup artifact)')
df = df.rename(columns={'em_pct': 'EM_pct'})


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

trades = df[['day', 'symbol', 'spot', 'EM_pct', 'side', 'short_call', 'long_call', 'short_put', 'long_put',
             'net_credit', 'pnl_pct', 'pnl_dollar', 'hit_target']].copy()
out = {'summaries': summaries, 'cum_series': cum_series,
       'trades': json.loads(trades.replace({np.nan: None}).to_json(orient='records')),
       'backtest_years': years}
json.dump(out, open('ic13_data.json', 'w'), allow_nan=False)
json.dump(monthly, open('ic13_monthly.json', 'w'), allow_nan=False)

print('years', round(years, 2), 'range', days_all[0], days_all[-1])
for sym in ('SPX', 'QQQ'):
    s = summaries[sym]
    print(sym, 'n=', s['n'], 'win=', round(s['win_rate'] * 100, 1), 'sum$=', round(s['sum_pnl_dollar']),
          'PF=', round(s['profit_factor'], 2), 'ann=', round(s['annualized_return_on_capital_pct']), '%/yr')
