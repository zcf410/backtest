"""
Rebuild final_strategy_data.json / monthly_data.json from trades_fade_sized_corrected_1558.csv --
the production ledger with 62 trades' exit values corrected (see zeroout_disagreements.csv):
those 62 trades' real option tick data (local qqq_spx_0dte_1m.sqlite) shows the spread never
reached the zero-out threshold, directly contradicting the original ledger's claimed exits.
All 62 disagree in the same direction (ledger too optimistic), so this is a one-way
correction, not resimulation noise.

Builds the full structure from scratch (summaries/cum_series/trades/risk), reusing the
exact formulas from apply_commission.py (already self-validated there against the
pre-commission stored values), then applies the same empirical commission.
"""
import json
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from apply_commission import (
    COMMISSION_PER_CONTRACT_LEG, LEGS_PER_ROUNDTRIP, commission,
    recompute_summary, recompute_symbol_risk, recompute_combined_risk, recompute_cum_series,
    max_drawdown, sharpe_like, t_stat, sortino_like,
)

IN_CSV = Path('trades_fade_sized_corrected_1558.csv')


def load_trades():
    trades = []
    with open(IN_CSV) as f:
        for r in csv.DictReader(f):
            trades.append({
                'day': r['day'], 'symbol': r['symbol'], 'broken_side': r['broken_side'],
                'sold_type': r['sold_type'], 'short_strike': float(r['short_strike']),
                'long_strike': float(r['long_strike']), 'net_credit': float(r['net_credit']),
                'contracts': int(r['contracts']), 'entry_time': r['entry_time'],
                'spot': float(r['spot']), 'pnl_pct': float(r['pnl_pct']),
                'pnl_dollar': float(r['pnl_dollar']), 'hit_target': r['hit_target'] == 'True',
            })
    return trades


def main():
    trades = load_trades()
    years_source = json.load(open('final_strategy_data.json'))
    years = years_source['risk']['COMBINED']['backtest_years']
    required_capital = {sym: years_source['risk'][sym]['required_capital'] for sym in ('SPX', 'QQQ')}
    required_capital_combined = years_source['risk']['COMBINED']['required_capital']

    # gross structure first (mirrors the original build, before commission)
    summaries = {}
    cum_series = {}
    risk = {}
    for sym in ('SPX', 'QQQ'):
        rows = [t for t in trades if t['symbol'] == sym]
        s = recompute_summary(rows)
        # pct-based fields (unaffected by commission, carried from the CSV's own pnl_pct)
        s['hit_rate'] = sum(1 for r in rows if r['hit_target']) / len(rows)
        pcts = [r['pnl_pct'] for r in rows]
        s['avg_pnl'] = sum(pcts) / len(pcts)
        sp = sorted(pcts)
        n = len(sp)
        s['median_pnl'] = sp[n // 2] if n % 2 else (sp[n // 2 - 1] + sp[n // 2]) / 2
        s['worst_pnl'] = min(pcts)
        s['best_pnl'] = max(pcts)
        s['sum_pnl'] = sum(pcts)
        s['n'] = len(rows)
        s['avg_credit_dollar'] = sum(r['net_credit'] * 100 * r['contracts'] for r in rows) / len(rows)
        s['avg_contracts'] = sum(r['contracts'] for r in rows) / len(rows)
        s['max_contracts'] = max(r['contracts'] for r in rows)
        summaries[sym] = s
        rows_sorted = sorted(rows, key=lambda r: r['day'])
        running_pct = 0.0
        for r in rows_sorted:
            running_pct += r['pnl_pct']
            r['_cum_pct'] = running_pct
        cum_series[sym] = recompute_cum_series(rows_sorted)
        risk[sym] = recompute_symbol_risk(rows, required_capital[sym], years)

    risk['COMBINED'] = recompute_combined_risk(trades, required_capital_combined, years)
    # sortino kept as a clearly-labeled standard-formula computation (gross, pre-commission
    # baseline) -- see apply_commission.py's own note on why the original formula couldn't be
    # reverse-matched.
    daily_combined = {}
    for t in trades:
        daily_combined.setdefault(t['day'], 0.0)
        daily_combined[t['day']] += t['pnl_dollar']
    risk['COMBINED']['quant']['sortino_daily_annualized'] = sortino_like(list(daily_combined.values()))

    for t in trades:
        t.pop('_cum_pct', None)

    data = {
        'summaries': summaries,
        'cum_series': cum_series,
        'trades': trades,
        'risk': risk,
    }
    json.dump(data, open('final_strategy_data.json', 'w'))
    print('Wrote final_strategy_data.json (gross, corrected trades, pre-commission).')

    # now apply commission exactly as apply_commission.py does, in place
    import apply_commission as ac
    ac.main()


if __name__ == '__main__':
    main()
