"""
Sweep the EOD flatten time -- current rule is 15:45 ET. Tests waiting longer (15:50, 15:55,
15:58, "last print of the day") for every trade that doesn't zero out by 15:45, using the
same validated methodology as backtest_fade_2yr_delay_compare.py (now bug-fixed: range from
bar high/low, entry tie-break nearest-in-time, real option prices not intrinsic-value at EOD).

Only re-touches trades whose exit_reason is 'eod_flatten' in the fixed 2yr rebuild (zeroed-out
trades are unaffected by this -- they already exited before 15:45 regardless of flatten time).
"""
import json
import sqlite3
from pathlib import Path
import backtest_fade_2yr_delay_compare as m

CANDIDATE_TIMES = ['15:45', '15:50', '15:55', '15:58', 'eod']


def cost_at_or_nearest(cost_series, target_time, day_last_time):
    if target_time == 'eod':
        target_time = day_last_time
    candidates = [t for t in cost_series if target_time <= t <= '16:10']
    if candidates:
        t = min(candidates, key=lambda tt: abs(m._mins(tt) - m._mins(target_time)))
        return cost_series[t]
    before = [t for t in cost_series if t <= target_time]
    if before:
        return cost_series[max(before)]
    return None


def main():
    conn = sqlite3.connect(str(m.DB_PATH))
    rows = json.load(open('fade_2yr_delay_compare.json'))
    traded = [r for r in rows if r['status'] == 'traded' and r['minutes_from_1100'] > 10]
    eod_trades = [r for r in traded if r['exit_reason'] != 'zeroed_out']
    print(f'Trades with 10min filter applied: {len(traded)}; of those, eod_flatten (not zeroed by 15:45): {len(eod_trades)}')

    results = []
    for r in eod_trades:
        sym, day = r['symbol'], r['day']
        right = r['right']
        short_strike, long_strike = r['short_strike'], r['long_strike']
        occ_pfx = m.occ_prefix(sym, day) + right
        short_contract = f'{occ_pfx}{int(round(short_strike * 1000)):08d}'
        long_contract = f'{occ_pfx}{int(round(long_strike * 1000)):08d}'
        short_map = m.option_minute_map(conn, day, short_contract)
        long_map = m.option_minute_map(conn, day, long_contract)
        if not short_map or not long_map:
            continue
        cost_series = m.merged_cost_series(short_map, long_map, r['fill_time'])
        day_times = sorted(set(short_map) | set(long_map))
        day_last_time = day_times[-1] if day_times else '16:00'

        row = {'symbol': sym, 'day': day, 'contracts': r['contracts'], 'net_credit': r['net_credit']}
        for ct in CANDIDATE_TIMES:
            cost = cost_at_or_nearest(cost_series, ct, day_last_time)
            if cost is None:
                row[ct] = None
                continue
            pnl_gross = round((r['net_credit'] - max(cost, 0.0)) * 100 * r['contracts'], 2)
            row[ct] = pnl_gross
        results.append(row)
    conn.close()

    with open('eod_flatten_sweep.json', 'w') as f:
        json.dump(results, f, indent=2)

    print(f'\n{len(results)} eod_flatten trades swept.')
    print(f"{'time':>8} {'total$':>12} {'avg$':>8} {'n_better_than_1545':>20} {'n_worse':>10}")
    base = '15:45'
    for ct in CANDIDATE_TIMES:
        vals = [r[ct] for r in results if r.get(ct) is not None and r.get(base) is not None]
        total = sum(vals)
        n = len(vals)
        better = sum(1 for r in results if r.get(ct) is not None and r.get(base) is not None and r[ct] > r[base])
        worse = sum(1 for r in results if r.get(ct) is not None and r.get(base) is not None and r[ct] < r[base])
        print(f"{ct:>8} {total:>12,.0f} {total/n:>8.1f} {better:>20} {worse:>10}")


if __name__ == '__main__':
    main()
