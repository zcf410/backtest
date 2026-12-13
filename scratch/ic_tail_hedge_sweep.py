"""
Tests adding a cheap far-OTM tail hedge (buy 1x call + 1x put each day, well outside the
condor's own long legs) to IC, instead of trying to predict/react to the macro-shock days
(VIX/opening-range/FOMC pre-entry filters and a cost-to-close stop-loss were all tested
earlier and either did nothing or made things worse -- see ic_vol_spike_skip_sweep.py,
ic_open_range_skip_sweep.py, and ic_stoploss_sweep.py in this same directory).

Target delta -> distance from spot, using the same EM_pct-as-approximate-1-sigma convention
the live strategy itself already uses for its ~0.15-delta short strike (EM_pct in
ic/ic_final_strategy_data.json is stored at entry time, consistent with how short_call's
distance from spot was chosen). z = N^-1(1-delta):
    delta  z
    0.01   2.326
    0.02   2.054
    0.03   1.881
    0.04   1.751
    0.05   1.645
target_strike = spot +/- z * (EM_pct/100) * spot, rounded to the NEAREST STRIKE THAT ACTUALLY
TRADED that day in the real options DB (available_strikes()) -- never an invented strike.

Hedge entry price: nearest real print to 13:00 ET (safe common time, at/after every entry
checkpoint for both symbols -- same seed time used in the EOD-flatten and stop-loss sweeps).
Hedge exit value: the LAST real print of the day for that contract (closest a 0DTE far-OTM
option gets to "letting it expire" in this dataset -- these often have very thin/no volume
near the literal close, so the last real trade print is the most honest available proxy;
contracts with zero prints all day are valued at $0, a deep-OTM option with no trades is
economically worthless, not a data gap to paper over).
"""
import json
import math
import sqlite3
import backtest_fade_2yr_delay_compare as m

START_TIME = '13:00'
DELTAS = [0.01, 0.02, 0.03, 0.04, 0.05]
Z_FOR_DELTA = {0.01: 2.326, 0.02: 2.054, 0.03: 1.881, 0.04: 1.751, 0.05: 1.645}
STRIKE_INCREMENT = {'SPX': 5.0, 'QQQ': 1.0}


def infer_entry_time(und_map, spot, window=('09:45', '12:05')):
    """Reverse-lookup the real entry clock time: find the minute in [window] whose
    underlying close is closest to the trade's recorded spot_at_entry. Needed because
    ic_final_strategy_data.json stores spot/EM_pct at entry but not the clock time itself
    (QQQ enters fixed at 10:00; SPX enters at whichever GEX checkpoint cleared, 10:00-12:00,
    not recorded). Pricing the hedge at a WRONG fixed time was tried twice and both failed
    for opposite reasons: 13:00 (too late -- spot may have already run toward the hedge
    strike, and too much theta already burned off vs a simultaneous real entry) and the
    day's first print (too early -- far more 0DTE time value than the condor's own entry
    ever paid for, inflating hedge cost far beyond what buying it AT entry would cost)."""
    best_t, best_diff = None, None
    for t, (h, l, c) in und_map.items():
        if not (window[0] <= t <= window[1]):
            continue
        diff = abs(c - spot)
        if best_diff is None or diff < best_diff:
            best_t, best_diff = t, diff
    return best_t


def hedge_strike(sym, spot, em_pct, z, side):
    distance = spot * (em_pct / 100.0) * z
    raw = spot + distance if side == 'C' else spot - distance
    inc = STRIKE_INCREMENT[sym]
    return round(raw / inc) * inc


def main():
    conn = sqlite3.connect(str(m.DB_PATH))
    d = json.load(open('ic/ic_final_strategy_data.json'))
    trades = d['trades']
    baseline_total = sum(t['pnl_dollar'] for t in trades)
    print(f'Baseline (no hedge): {len(trades)} trades, total=${baseline_total:,.0f}\n')

    for delta in DELTAS:
        z = Z_FOR_DELTA[delta]
        hedge_total = 0.0
        hedge_cost_total = 0.0
        n_no_em = 0
        n_worthless_hedge = 0
        by_day = {}
        for r in trades:
            sym, day = r['symbol'], r['day']
            em_pct = r.get('EM_pct')
            if not em_pct:
                n_no_em += 1
                by_day.setdefault(day, 0.0)
                by_day[day] += r['pnl_dollar']
                continue
            spot = r['spot']
            und_map = m.load_underlying_minute_map(conn, sym, day)
            entry_time = infer_entry_time(und_map, spot) if und_map else None
            if entry_time is None:
                n_no_em += 1
                by_day.setdefault(day, 0.0)
                by_day[day] += r['pnl_dollar']
                continue
            call_strike = hedge_strike(sym, spot, em_pct, z, 'C')
            put_strike = hedge_strike(sym, spot, em_pct, z, 'P')
            strikes_c = m.available_strikes(conn, sym, day, 'C')
            strikes_p = m.available_strikes(conn, sym, day, 'P')
            call_strike = m.nearest_strike(strikes_c, call_strike) if strikes_c else None
            put_strike = m.nearest_strike(strikes_p, put_strike) if strikes_p else None

            hedge_pnl = 0.0
            for strike, right in ((call_strike, 'C'), (put_strike, 'P')):
                if strike is None:
                    continue
                occ_pfx = m.occ_prefix(sym, day) + right
                contract = f'{occ_pfx}{int(round(strike * 1000)):08d}'
                price_map = m.option_minute_map(conn, day, contract)
                if not price_map:
                    n_worthless_hedge += 1
                    continue
                entry_price = m._nearest_price(price_map, entry_time)
                last_time = max(price_map)
                exit_price = price_map[last_time]
                if entry_price is None:
                    continue
                leg_pnl = round((exit_price - entry_price) * 100, 2)
                hedge_pnl += leg_pnl
                hedge_cost_total += entry_price * 100

            hedge_total += hedge_pnl
            by_day.setdefault(day, 0.0)
            by_day[day] += r['pnl_dollar'] + hedge_pnl

        new_total = sum(by_day.values())
        delta_vs_base = new_total - baseline_total
        print(f'=== delta={delta} (z={z}) ===')
        print(f'  hedge total P&L: ${hedge_total:+,.0f}  (total hedge premium paid: ${hedge_cost_total:,.0f})')
        print(f'  combined new total: ${new_total:,.0f}   delta vs baseline: ${delta_vs_base:+,.0f}')

    # Detail at delta=0.02 on the worst 15 days
    print('\n=== Detail at delta=0.02: worst 15 days, hedge contribution ===')
    delta = 0.02
    z = Z_FOR_DELTA[delta]
    by_day_orig = {}
    by_day_hedge = {}
    for r in trades:
        by_day_orig.setdefault(r['day'], 0.0)
        by_day_orig[r['day']] += r['pnl_dollar']
    for r in trades:
        sym, day = r['symbol'], r['day']
        em_pct = r.get('EM_pct')
        by_day_hedge.setdefault(day, 0.0)
        if not em_pct:
            continue
        spot = r['spot']
        und_map = m.load_underlying_minute_map(conn, sym, day)
        entry_time = infer_entry_time(und_map, spot) if und_map else None
        if entry_time is None:
            continue
        call_strike = hedge_strike(sym, spot, em_pct, z, 'C')
        put_strike = hedge_strike(sym, spot, em_pct, z, 'P')
        strikes_c = m.available_strikes(conn, sym, day, 'C')
        strikes_p = m.available_strikes(conn, sym, day, 'P')
        call_strike = m.nearest_strike(strikes_c, call_strike) if strikes_c else None
        put_strike = m.nearest_strike(strikes_p, put_strike) if strikes_p else None
        for strike, right in ((call_strike, 'C'), (put_strike, 'P')):
            if strike is None:
                continue
            occ_pfx = m.occ_prefix(sym, day) + right
            contract = f'{occ_pfx}{int(round(strike * 1000)):08d}'
            price_map = m.option_minute_map(conn, day, contract)
            if not price_map:
                continue
            entry_price = m._nearest_price(price_map, entry_time)
            last_time = max(price_map)
            exit_price = price_map[last_time]
            if entry_price is None:
                continue
            by_day_hedge[day] += round((exit_price - entry_price) * 100, 2)
    conn.close()
    worst = sorted(by_day_orig.items(), key=lambda kv: kv[1])[:15]
    print(f"{'day':>12} {'orig':>9} {'hedge_pnl':>10} {'new_total':>10}")
    for day, orig in worst:
        hpnl = by_day_hedge.get(day, 0.0)
        print(f"{day:>12} {orig:>9,.0f} {hpnl:>10,.0f} {orig+hpnl:>10,.0f}")


if __name__ == '__main__':
    main()
