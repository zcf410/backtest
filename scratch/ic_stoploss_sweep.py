"""
Tests an intraday cost_to_close stop-loss for IC -- the "technical indicator" version of
catching a news/macro shock is just watching the condor's own replacement cost spike, since
that's exactly what a big unexpected move produces in real time (no separate VIX/price feed
needed, it's the position's own P&L). Currently trade_ic.py's check_exit has NO stop-loss at
all -- only zero-out (cost_to_close <= 0.01) or EOD flatten (15:45 ET), see ic/trade_ic.py:1539-1543.

Methodology: same real per-minute option price DB as sweep_ic_eod_flatten_time.py. For every
trade, build the merged call-side and put-side cost_to_close series from 13:00 ET onward (safe
seed time, at/after every real entry checkpoint for both symbols). Walk forward minute by
minute; the first time cost_to_close >= stop_mult * net_credit, exit there at that price
instead of waiting for zero-out/EOD. Run across ALL 984 trades (not just the EOD-flatten
subset) since a stop-loss can also cut into a trade that would have recovered by zero-out or
by 15:45 -- that give-back is a real cost of the rule, not something to exclude.
"""
import json
import sqlite3
import backtest_fade_2yr_delay_compare as m

START_TIME = '13:00'
STOP_MULTS = [1.5, 2.0, 2.5, 3.0, 4.0, 5.0]


def leg_contract(symbol, day, strike, right):
    occ_pfx = m.occ_prefix(symbol, day) + right
    return f'{occ_pfx}{int(round(strike * 1000)):08d}'


def walk_forward_cost(call_series, put_series, start_time='16:00'):
    """Minute-by-minute cost_to_close from start_time to end of day, merging call+put series."""
    times = sorted(t for t in (set(call_series) | set(put_series)) if t >= start_time)
    out = []
    last_call, last_put = None, None
    for t in sorted(set(call_series) | set(put_series)):
        if t in call_series:
            last_call = call_series[t]
        if t in put_series:
            last_put = put_series[t]
        if t >= start_time and last_call is not None and last_put is not None:
            out.append((t, last_call + last_put))
    return out


def main():
    conn = sqlite3.connect(str(m.DB_PATH))
    d = json.load(open('ic/ic_final_strategy_data.json'))
    trades = d['trades']
    baseline_total = sum(t['pnl_dollar'] for t in trades)
    print(f'Baseline (no stop): {len(trades)} trades, total=${baseline_total:,.0f}\n')

    # pre-load per-trade cost walk once, reuse across all stop_mult thresholds
    walks = []
    skipped = 0
    for r in trades:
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
        walk = walk_forward_cost(call_series, put_series, START_TIME)
        walks.append((r, walk))
    conn.close()
    print(f'{len(walks)} trades have full minute coverage ({skipped} skipped)\n')

    print(f"{'stop_mult':>10} {'n_stopped':>10} {'new_total':>12} {'delta':>10} {'n_improved':>11} {'n_worse':>9}")
    for mult in STOP_MULTS:
        new_total = 0.0
        n_stopped = n_improved = n_worse = 0
        for r, walk in walks:
            credit = r['net_credit']
            stop_level = mult * credit
            stopped_pnl = None
            for t, cost in walk:
                if cost >= stop_level:
                    stopped_pnl = round((credit - cost) * 100, 2)
                    break
            if stopped_pnl is None:
                final_pnl = r['pnl_dollar']
            else:
                final_pnl = stopped_pnl
                n_stopped += 1
                if final_pnl > r['pnl_dollar']:
                    n_improved += 1
                elif final_pnl < r['pnl_dollar']:
                    n_worse += 1
            new_total += final_pnl
        delta = new_total - baseline_total
        print(f"{mult:>10.1f} {n_stopped:>10} {new_total:>12,.0f} {delta:>+10,.0f} {n_improved:>11} {n_worse:>9}")

    # detail at the best-looking threshold found above -- show which of the worst days got cut
    print('\n=== Detail at stop_mult=2.5x: which of the worst days got cut, and at what P&L? ===')
    mult = 2.5
    by_day = {}
    for r, walk in walks:
        credit = r['net_credit']
        stop_level = mult * credit
        stopped_pnl = None
        for t, cost in walk:
            if cost >= stop_level:
                stopped_pnl = round((credit - cost) * 100, 2)
                stop_time = t
                break
        final_pnl = stopped_pnl if stopped_pnl is not None else r['pnl_dollar']
        by_day.setdefault(r['day'], {'orig': 0.0, 'new': 0.0})
        by_day[r['day']]['orig'] += r['pnl_dollar']
        by_day[r['day']]['new'] += final_pnl
    worst_orig = sorted(by_day.items(), key=lambda kv: kv[1]['orig'])[:15]
    print(f"{'day':>12} {'orig_pnl':>10} {'with_stop':>11} {'improvement':>12}")
    for day, v in worst_orig:
        print(f"{day:>12} {v['orig']:>10,.0f} {v['new']:>11,.0f} {v['new']-v['orig']:>+12,.0f}")


if __name__ == '__main__':
    main()
