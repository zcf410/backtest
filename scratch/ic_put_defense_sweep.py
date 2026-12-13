"""
Tests a put-side defense rule for IC, motivated by the finding that 10/14 of the worst SPX
condor days breached the PUT side specifically (vs 3/14 call side) -- see conversation.
Rule: manage each side of the condor independently (not as one combined position, which is
what the existing backtest/live bot does). The put spread closes immediately the moment the
underlying touches or crosses the short put strike ("tested"); otherwise both sides follow
the normal zero-out(<=$0.01)/EOD-flatten(15:45) rule on their OWN cost, independent of the
other side.

To isolate the true effect of the defense rule (not an artifact of switching from combined to
per-leg management), this reports THREE numbers per trade:
  1. baseline        -- original combined-exit backtest number (ic_final_strategy_data.json)
  2. legs-independent -- same zero-out/EOD rule, but call and put managed independently,
                         NO early put defense (isolates the effect of decoupling alone)
  3. with put-defense -- legs-independent PLUS the "close put when short strike touched" rule

Entry time per trade is inferred the same way as ic_tail_hedge_sweep.py (reverse-match the
recorded spot_at_entry against the underlying's own 1-min closes in the 09:45-12:05 window,
since exact entry clock time isn't stored, only spot/EM% at entry).
"""
import json
import sqlite3
import backtest_fade_2yr_delay_compare as m
import sys
sys.path.insert(0, 'scratch')
from ic_tail_hedge_sweep import infer_entry_time

ZERO_OUT = 0.01
EOD_FLATTEN = '15:45'


def leg_series_from_entry(price_map, entry_time):
    """Forward-filled minute series for one leg, from entry_time onward (reuses the nearest-
    price/forward-carry convention already validated in backtest_fade_2yr_delay_compare.py)."""
    first = m._nearest_price(price_map, entry_time)
    out = {}
    if first is not None:
        out[entry_time] = first
    last = first
    for t in sorted(t for t in price_map if t > entry_time):
        last = price_map[t]
        out[t] = last
    return out


def side_exit(cost_series, defense_touch_time=None):
    """Walk the cost series forward; exit at zero-out, EOD, or (if given) the defense
    trigger time, whichever comes first. Returns (exit_cost, exit_time)."""
    for t in sorted(cost_series):
        c = cost_series[t]
        if defense_touch_time is not None and t >= defense_touch_time:
            return cost_series[t], t
        if c <= ZERO_OUT:
            return c, t
        if t >= EOD_FLATTEN:
            return c, t
    if not cost_series:
        return None, None
    last_t = max(cost_series)
    return cost_series[last_t], last_t


def main():
    conn = sqlite3.connect(str(m.DB_PATH))
    d = json.load(open('ic/ic_final_strategy_data.json'))
    trades = [t for t in d['trades'] if t['symbol'] == 'SPX']
    baseline_total = sum(t['pnl_dollar'] for t in trades)

    legs_indep_total = 0.0
    defense_total = 0.0
    n_defended = 0
    skipped = 0
    per_trade = []

    for r in trades:
        day = r['day']
        spot = r['spot']
        und_map = m.load_underlying_minute_map(conn, 'SPX', day)
        entry_time = infer_entry_time(und_map, spot) if und_map else None
        if entry_time is None:
            skipped += 1
            continue

        occ_c = m.occ_prefix('SPX', day) + 'C'
        occ_p = m.occ_prefix('SPX', day) + 'P'
        sc_map = m.option_minute_map(conn, day, f'{occ_c}{int(round(r["short_call"]*1000)):08d}')
        lc_map = m.option_minute_map(conn, day, f'{occ_c}{int(round(r["long_call"]*1000)):08d}')
        sp_map = m.option_minute_map(conn, day, f'{occ_p}{int(round(r["short_put"]*1000)):08d}')
        lp_map = m.option_minute_map(conn, day, f'{occ_p}{int(round(r["long_put"]*1000)):08d}')
        if not all((sc_map, lc_map, sp_map, lp_map)):
            skipped += 1
            continue

        call_series = m.merged_cost_series(sc_map, lc_map, entry_time)
        put_series = m.merged_cost_series(sp_map, lp_map, entry_time)
        call_credit = call_series.get(entry_time)
        put_credit = put_series.get(entry_time)
        if call_credit is None or put_credit is None:
            skipped += 1
            continue

        call_exit, _ = side_exit(call_series)
        put_exit_noDef, _ = side_exit(put_series)
        call_pnl = round((call_credit - max(call_exit, 0)) * 100, 2) if call_exit is not None else 0.0
        put_pnl_noDef = round((put_credit - max(put_exit_noDef, 0)) * 100, 2) if put_exit_noDef is not None else 0.0
        legs_indep_pnl = call_pnl + put_pnl_noDef
        legs_indep_total += legs_indep_pnl

        # defense: first time underlying touches/crosses short put strike, at/after entry
        touch_time = min((t for t, (h, l, c) in und_map.items() if t >= entry_time and l <= r['short_put']), default=None)

        put_exit_def, def_t = side_exit(put_series, defense_touch_time=touch_time)
        put_pnl_def = round((put_credit - max(put_exit_def, 0)) * 100, 2) if put_exit_def is not None else 0.0
        defense_pnl = call_pnl + put_pnl_def
        defense_total += defense_pnl
        if touch_time is not None:
            n_defended += 1

        per_trade.append({
            'day': day, 'baseline': r['pnl_dollar'], 'legs_indep': round(legs_indep_pnl, 2),
            'with_defense': round(defense_pnl, 2), 'defended': touch_time is not None,
            'call_pnl': round(call_pnl, 2), 'put_pnl_noDef': round(put_pnl_noDef, 2), 'put_pnl_def': round(put_pnl_def, 2),
        })

    conn.close()
    print(f'{len(trades)} trades, {len(per_trade)} fully priced, {skipped} skipped (missing data)\n')
    print(f'1. baseline (combined exit, original backtest):     ${baseline_total:,.0f}')
    print(f'2. legs-independent (no defense, decoupled only):   ${legs_indep_total:,.0f}  (delta vs baseline: {legs_indep_total-baseline_total:+,.0f})')
    print(f'3. with put-defense (close put when strike touched): ${defense_total:,.0f}  (delta vs legs-independent: {defense_total-legs_indep_total:+,.0f})')
    print(f'   put side defended on {n_defended}/{len(per_trade)} trades ({n_defended/len(per_trade)*100:.0f}%)')

    json.dump(per_trade, open('scratch/ic_put_defense_detail.json', 'w'), indent=2)

    print('\nWorst 15 baseline days -- how the defense changes them:')
    worst = sorted(per_trade, key=lambda x: x['baseline'])[:15]
    print(f"{'day':>12} {'baseline':>9} {'legs_indep':>11} {'with_defense':>13} {'defended?':>10}")
    for x in worst:
        print(f"{x['day']:>12} {x['baseline']:>9,.0f} {x['legs_indep']:>11,.0f} {x['with_defense']:>13,.0f} {str(x['defended']):>10}")


if __name__ == '__main__':
    main()
