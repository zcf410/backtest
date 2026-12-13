"""
Aggregate trades_fade_sb.csv (Range Fade S&B buy-only backtest) into
final_strategy_data_sb.json for report_fade_sb.html. New files only --
does not touch final_strategy_data.json / report.html.
"""
import csv
import json
from pathlib import Path
from collections import defaultdict

IN_CSV = Path('trades_fade_sb.csv')
OUT_JSON = Path('final_strategy_data_sb.json')
SYMS = ['SPX', 'QQQ']


def summarize(trades):
    n = len(trades)
    if n == 0:
        return {'n': 0, 'win_rate': 0, 'sum': 0, 'avg': 0, 'worst': 0, 'best': 0, 'max_dd': 0,
                'ann_return': 0, 'required_capital': 0}
    pnls = [t['pnl_dollar'] for t in trades]
    wins = sum(1 for p in pnls if p > 0)
    cum, peak, max_dd = 0.0, 0.0, 0.0
    for t in sorted(trades, key=lambda r: r['day']):
        cum += t['pnl_dollar']
        peak = max(peak, cum)
        max_dd = min(max_dd, cum - peak)
    required_capital = max(t['entry_price'] * 100 * t['contracts'] for t in trades)
    span_days = (max(t['day'] for t in trades) - min(t['day'] for t in trades)).days or 1
    years = span_days / 365
    total = sum(pnls)
    ann_return = (total / required_capital / years * 100) if required_capital else 0
    return {
        'n': n,
        'win_rate': wins / n * 100,
        'sum': total,
        'avg': total / n,
        'worst': min(pnls),
        'best': max(pnls),
        'max_dd': max_dd,
        'ann_return': ann_return,
        'required_capital': required_capital,
    }


def cum_series(trades):
    cum = 0.0
    out = []
    for t in sorted(trades, key=lambda r: r['day']):
        cum += t['pnl_dollar']
        out.append({'day': t['day'].isoformat(), 'cum': cum})
    return out


def main():
    from datetime import datetime
    with open(IN_CSV) as f:
        rows = list(csv.DictReader(f))

    by_sym = defaultdict(list)
    for r in rows:
        if r['error']:
            continue
        t = {
            'day': datetime.strptime(r['day'], '%Y-%m-%d').date(),
            'symbol': r['symbol'],
            'broken_side': r['broken_side'],
            'right': r['right'],
            'strike': float(r['strike']),
            'entry_time': r['entry_time'],
            'entry_price': float(r['entry_price']),
            'exit_time': r['exit_time'],
            'exit_price': float(r['exit_price']),
            'contracts': int(r['contracts']),
            'pnl_dollar': float(r['pnl_dollar']),
        }
        by_sym[t['symbol']].append(t)

    summaries = {sym: summarize(by_sym[sym]) for sym in SYMS}
    series = {sym: cum_series(by_sym[sym]) for sym in SYMS}
    trades_out = {
        sym: [
            {
                'day': t['day'].isoformat(), 'side': t['broken_side'], 'right': t['right'],
                'strike': t['strike'], 'entry_time': t['entry_time'], 'entry_price': t['entry_price'],
                'exit_time': t['exit_time'], 'exit_price': t['exit_price'], 'contracts': t['contracts'],
                'pnl_dollar': t['pnl_dollar'],
            }
            for t in sorted(by_sym[sym], key=lambda r: r['day'])
        ]
        for sym in SYMS
    }

    all_trades = [t for sym in SYMS for t in by_sym[sym]]
    combined = summarize(all_trades)
    combined_series = cum_series(all_trades)

    data = {
        'summaries': summaries,
        'cum_series': series,
        'trades': trades_out,
        'combined': combined,
        'combined_series': combined_series,
    }
    OUT_JSON.write_text(json.dumps(data))
    print(f'Wrote {OUT_JSON} -- combined: n={combined["n"]} sum=${combined["sum"]:.0f} '
          f'win_rate={combined["win_rate"]:.1f}%')
    for sym in SYMS:
        s = summaries[sym]
        print(f'  {sym}: n={s["n"]} win_rate={s["win_rate"]:.1f}% sum=${s["sum"]:.0f} '
              f'avg=${s["avg"]:.0f} max_dd=${s["max_dd"]:.0f} ann={s["ann_return"]:.0f}%/yr')


if __name__ == '__main__':
    main()
