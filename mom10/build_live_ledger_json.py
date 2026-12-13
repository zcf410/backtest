"""
Turns live_trades.csv (appended to by trade_mom10.py as paper trades fill)
into live_ledger_data.json, in the same record shape the backtest ledger
uses, so report_atrmom's "Live Trading Ledger" section can reuse the exact
same rendering code as the backtest ledger.

Run after any trading session to refresh the report's live section:
    python3 build_live_ledger_json.py
"""
import csv
import json
from pathlib import Path

HERE = Path(__file__).parent
CSV_PATH = HERE / 'live_trades.csv'
OUT_PATH = HERE / 'live_ledger_data.json'


def main():
    trades = []
    if CSV_PATH.exists():
        with open(CSV_PATH, newline='') as f:
            for row in csv.DictReader(f):
                trades.append({
                    'day': row['day'],
                    'symbol': row['symbol'],
                    'right': row['right'],
                    'strike': float(row['strike']),
                    'entry_price': float(row['entry_price']),
                    'exit_price': float(row['exit_price']),
                    'contracts': int(row['contracts']),
                    'pnl_pct': float(row['pnl_pct']),
                    'pnl_dollar': float(row['pnl_dollar']),
                    'hit_target': row['hit_target'] in ('True', 'true', '1'),
                    'entry_time': row.get('entry_time', ''),
                    'exit_time': row.get('exit_time', ''),
                })
    trades.sort(key=lambda t: (t['symbol'], t['day']))

    n = len(trades)
    wins = sum(1 for t in trades if t['pnl_dollar'] > 0)
    sum_dollar = sum(t['pnl_dollar'] for t in trades)
    out = {
        'trades': trades,
        'summary': {
            'n': n,
            'win_rate': (wins / n) if n else None,
            'sum_pnl_dollar': sum_dollar,
        },
    }
    with open(OUT_PATH, 'w') as f:
        json.dump(out, f)
    print(f'saved {OUT_PATH}: n={n} win_rate={(wins/n*100):.1f}% sum=${sum_dollar:+.0f}' if n
          else f'saved {OUT_PATH}: no live trades yet')


if __name__ == '__main__':
    main()
