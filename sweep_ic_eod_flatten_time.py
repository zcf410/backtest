"""
IC's analogue of sweep_eod_flatten_time.py -- sweeps the EOD flatten time (current rule
15:45 ET, same ZERO_OUT_THRESH-or-15:45-flatten logic as ic/trade_ic.py's check_exit) across
the 389 condor trades in ic/ic_final_strategy_data.json that did NOT hit the zero-out exit
(hit_target == False) -- those are untouched by this knob regardless of flatten time.

Uses the same real per-minute option price DB and nearest-price/forward-carry methodology as
backtest_fade_2yr_delay_compare.py / sweep_eod_flatten_time.py. qty is always 1 in this
dataset (confirmed by reconciling pnl_dollar against net_credit*(1-pnl_pct/100) for several
rows). Start time for the forward-carry series is pinned to 13:00 ET, which is at or after
every real entry checkpoint for both symbols (QQQ fixed 10:00, SPX GEX checkpoints through
12:00, overlay 13:00) -- cost_to_close near EOD only depends on the series having been
seeded by then, not on the true fill time.
"""
import json
import sqlite3
import backtest_fade_2yr_delay_compare as m

CANDIDATE_TIMES = ['15:45', '15:50', '15:55', '15:58', 'eod']
START_TIME = '13:00'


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


def leg_contract(symbol, day, strike, right):
    occ_pfx = m.occ_prefix(symbol, day) + right
    return f'{occ_pfx}{int(round(strike * 1000)):08d}'


def main():
    conn = sqlite3.connect(str(m.DB_PATH))
    d = json.load(open('ic/ic_final_strategy_data.json'))
    trades = d['trades']
    eod_trades = [t for t in trades if t.get('hit_target') is False]
    print(f'Total trades: {len(trades)}; eod_flatten (not zeroed by 15:45): {len(eod_trades)}')

    results = []
    skipped = 0
    for r in eod_trades:
        sym, day = r['symbol'], r['day']
        sc = leg_contract(sym, day, r['short_call'], 'C')
        lc = leg_contract(sym, day, r['long_call'], 'C')
        sp = leg_contract(sym, day, r['short_put'], 'P')
        lp = leg_contract(sym, day, r['long_put'], 'P')
        sc_map = m.option_minute_map(conn, day, sc)
        lc_map = m.option_minute_map(conn, day, lc)
        sp_map = m.option_minute_map(conn, day, sp)
        lp_map = m.option_minute_map(conn, day, lp)
        if not all((sc_map, lc_map, sp_map, lp_map)):
            skipped += 1
            continue
        call_series = m.merged_cost_series(sc_map, lc_map, START_TIME)
        put_series = m.merged_cost_series(sp_map, lp_map, START_TIME)
        day_times = sorted(set(sc_map) | set(lc_map) | set(sp_map) | set(lp_map))
        day_last_time = day_times[-1] if day_times else '16:00'

        row = {'symbol': sym, 'day': day, 'net_credit': r['net_credit'], 'pnl_dollar_1545': r['pnl_dollar']}
        for ct in CANDIDATE_TIMES:
            call_cost = cost_at_or_nearest(call_series, ct, day_last_time)
            put_cost = cost_at_or_nearest(put_series, ct, day_last_time)
            if call_cost is None or put_cost is None:
                row[ct] = None
                continue
            cost_to_close = max(call_cost, 0.0) + max(put_cost, 0.0)
            pnl = round((r['net_credit'] - cost_to_close) * 100, 2)
            row[ct] = pnl
        results.append(row)
    conn.close()

    with open('ic/ic_eod_flatten_sweep.json', 'w') as f:
        json.dump(results, f, indent=2)

    print(f'\n{len(results)} eod_flatten condor trades swept ({skipped} skipped -- missing minute data).')
    print(f"{'time':>8} {'total$':>12} {'avg$':>8} {'n_better_than_1545':>20} {'n_worse':>10}")
    base = '15:45'
    for ct in CANDIDATE_TIMES:
        vals = [row[ct] for row in results if row.get(ct) is not None and row.get(base) is not None]
        n = len(vals)
        if n == 0:
            continue
        total = sum(vals)
        better = sum(1 for row in results if row.get(ct) is not None and row.get(base) is not None and row[ct] > row[base])
        worse = sum(1 for row in results if row.get(ct) is not None and row.get(base) is not None and row[ct] < row[base])
        print(f"{ct:>8} {total:>12,.0f} {total/n:>8.1f} {better:>20} {worse:>10}")

    print('\nBy symbol:')
    for sym in ('SPX', 'QQQ'):
        sym_rows = [row for row in results if row['symbol'] == sym]
        if not sym_rows:
            continue
        print(f'  {sym} (n={len(sym_rows)}):')
        for ct in CANDIDATE_TIMES:
            vals = [row[ct] for row in sym_rows if row.get(ct) is not None]
            if not vals:
                continue
            print(f'    {ct:>8} total={sum(vals):>10,.0f}  avg={sum(vals)/len(vals):>7.1f}')


if __name__ == '__main__':
    main()
