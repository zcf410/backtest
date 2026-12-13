"""
Merges three sources into one full-history dataset for the "IC Delta 0.10"
report, extending it through November 2026 and switching SPX's GEX source
from the hand-rolled volume-proxy to the real historical cache:

1. ic_delta010_realgex.csv -- local-DB history (2024-10-16 to 2026-10-23),
   delta 0.10, SPX gated by real GEX (owl_gex_cache), QQQ unfiltered.
2. ic_november_owl_realgex.json -- SPX November 2026 trades (OWL-fetched
   option prices, real-GEX entry-gate-only variant, field 'pnl_a'/'exit_a'/
   'reason_a' -- NOT the continuous-monitor variant, to match the main
   sleeve's actual (gate-only) live behavior).
3. ic_november_owl_main.json -- QQQ November 2026 trades (OWL-fetched, no
   GEX, fixed 10:00 entry -- QQQ's normal methodology, unchanged).

The November sources didn't save per-trade strike/spot/EM_pct (only
day/credit/exit/pnl) for the SPX real-GEX rows, so those columns are left
None for November SPX rows -- cosmetic gap only (trade-level hover detail),
does not affect any P&L/win-rate/PF/cumulative-curve calculation, which only
need day/symbol/net_credit/exit_val/exit_reason/pnl_dollar/pnl_pct/hit_target.
"""
import json
import pandas as pd
import numpy as np

cur = pd.read_csv('ic_delta010_realgex.csv')
cur = cur[['day', 'symbol', 'spot', 'EM_pct', 'short_call', 'long_call', 'short_put', 'long_put',
           'net_credit', 'exit_val', 'exit_reason', 'pnl_dollar', 'pnl_pct', 'hit_target']]

nov_spx = json.load(open('ic_november_owl_realgex.json'))
nov_spx_rows = []
for r in nov_spx:
    if r.get('status') != 'traded':
        continue
    net_credit = r['net_credit']
    exit_val = r['exit_a']
    nov_spx_rows.append({
        'day': r['day'], 'symbol': 'SPX', 'spot': None, 'EM_pct': None,
        'short_call': None, 'long_call': None, 'short_put': None, 'long_put': None,
        'net_credit': net_credit, 'exit_val': exit_val, 'exit_reason': r['reason_a'],
        'pnl_dollar': r['pnl_a'],
        'pnl_pct': (net_credit - exit_val) / net_credit * 100 if net_credit else None,
        'hit_target': r['reason_a'] == 'zeroed_out',
    })
nov_spx_df = pd.DataFrame(nov_spx_rows)

nov_main = json.load(open('ic_november_owl_main.json'))
nov_qqq_rows = []
for r in nov_main:
    if r.get('status') != 'traded' or r.get('symbol') != 'QQQ':
        continue
    nov_qqq_rows.append({
        'day': r['day'], 'symbol': 'QQQ', 'spot': r['spot'], 'EM_pct': None,
        'short_call': r['short_call'], 'long_call': r['long_call'],
        'short_put': r['short_put'], 'long_put': r['long_put'],
        'net_credit': r['net_credit'], 'exit_val': r['exit_val'], 'exit_reason': r['exit_reason'],
        'pnl_dollar': r['pnl_dollar'], 'pnl_pct': r['pnl_pct'], 'hit_target': r['hit_target'],
    })
nov_qqq_df = pd.DataFrame(nov_qqq_rows)

combined = pd.concat([cur, nov_spx_df, nov_qqq_df], ignore_index=True).sort_values(['day', 'symbol']).reset_index(drop=True)
combined.to_csv('ic_delta010_realgex_full.csv', index=False)

print('rows:', len(combined), 'date range:', combined.day.min(), '..', combined.day.max())
for sym in ('SPX', 'QQQ'):
    d = combined[(combined.symbol == sym)].dropna(subset=['net_credit', 'exit_val', 'pnl_dollar', 'pnl_pct'])
    n = len(d)
    gp = d.pnl_dollar[d.pnl_dollar > 0].sum()
    gl = -d.pnl_dollar[d.pnl_dollar <= 0].sum()
    pf = gp / gl if gl else float('inf')
    print(f"{sym}: n={n} win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} "
          f"worst=${d.pnl_dollar.min():.0f} PF={pf:.2f}")
