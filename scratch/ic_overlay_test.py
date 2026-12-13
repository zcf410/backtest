"""
Combined/overlay test: run the CURRENT strategy (GEX-gated 10:00 entry,
4-leg IC, delta 0.15) and the NEW 13:00+GEX(SPX)/13:00(QQQ) single-side
variant SIMULTANEOUSLY, as two independent position sleeves on the same
days -- sum their P&L per day/symbol to see the combined portfolio result,
including what happens on days both sleeves trade (stacked risk).

Both datasets cover the identical local-DB date range (2024-10-16 ..
2026-10-23) so this is apples-to-apples; the current-strategy leg uses the
pre-OWL-extension snapshot specifically for that reason.
"""
import json
import pandas as pd

cur = pd.DataFrame(json.load(open('../ic_final_strategy_data_pre_owl_extension_backup.json'))['trades'])
cur = cur[['day', 'symbol', 'pnl_dollar']].rename(columns={'pnl_dollar': 'pnl_current'})

overlay = pd.read_csv('ic_afternoon_sigma_gex.csv')[['day', 'symbol', 'pnl_dollar']].rename(columns={'pnl_dollar': 'pnl_overlay'})

merged = pd.merge(cur, overlay, on=['day', 'symbol'], how='outer')
merged['pnl_current'] = merged['pnl_current'].fillna(0.0)
merged['pnl_overlay'] = merged['pnl_overlay'].fillna(0.0)
merged['pnl_combined'] = merged['pnl_current'] + merged['pnl_overlay']
merged['both_traded'] = (merged['pnl_current'] != 0) & (merged['pnl_overlay'] != 0)

merged.to_csv('ic_overlay_test.csv', index=False)

print('=== Per symbol ===')
for sym in ('SPX', 'QQQ'):
    d = merged[merged.symbol == sym]
    n_both = d.both_traded.sum()
    n_cur_only = ((d.pnl_current != 0) & (d.pnl_overlay == 0)).sum()
    n_overlay_only = ((d.pnl_current == 0) & (d.pnl_overlay != 0)).sum()
    gross_p = d.pnl_combined[d.pnl_combined > 0].sum()
    gross_l = -d.pnl_combined[d.pnl_combined < 0].sum()
    pf = gross_p / gross_l if gross_l else float('inf')
    print(f'\n{sym}: {n_both} days both sleeves traded, {n_cur_only} current-only, {n_overlay_only} overlay-only')
    print(f'  current alone   : sum$={d.pnl_current.sum():+.0f}')
    print(f'  overlay alone   : sum$={d.pnl_overlay.sum():+.0f}')
    print(f'  COMBINED        : sum$={d.pnl_combined.sum():+.0f} win={(d.pnl_combined>0).mean()*100:.1f}% '
          f'worst=${d.pnl_combined.min():.0f} PF={pf:.2f}')
    if n_both:
        both = d[d.both_traded]
        print(f'  on the {n_both} stacked days: avg combined pnl=${both.pnl_combined.mean():+.1f}, '
              f'worst stacked day=${both.pnl_combined.min():.0f} (current alone that day would be '
              f'${both.loc[both.pnl_combined.idxmin(), "pnl_current"]:+.0f})')

print('\n=== Whole portfolio (SPX+QQQ combined), per day ===')
by_day = merged.groupby('day')[['pnl_current', 'pnl_overlay', 'pnl_combined']].sum()
print(f"current strategy only : sum$={by_day.pnl_current.sum():+.0f}, worst day=${by_day.pnl_current.min():.0f}")
print(f"overlay only          : sum$={by_day.pnl_overlay.sum():+.0f}, worst day=${by_day.pnl_overlay.min():.0f}")
gross_p = by_day.pnl_combined[by_day.pnl_combined > 0].sum()
gross_l = -by_day.pnl_combined[by_day.pnl_combined < 0].sum()
pf = gross_p / gross_l if gross_l else float('inf')
print(f"COMBINED portfolio    : sum$={by_day.pnl_combined.sum():+.0f}, worst day=${by_day.pnl_combined.min():.0f}, "
      f"win={(by_day.pnl_combined>0).mean()*100:.1f}%, PF={pf:.2f}")
print(f"worst day WITHOUT overlay would have been: ${by_day.loc[by_day.pnl_combined.idxmin(), 'pnl_current']:+.0f}")
