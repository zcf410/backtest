"""
Tests an intraday open-range skip rule for IC: using only 1-min underlying bars from
market open (09:30) up to a cutoff BEFORE IC's own entry window starts (09:30-12:00 checks),
compute how far price has already moved, and see whether an early-range filter predicts
the day's eventual blowout days better than yesterday's VIX did (see
ic_vol_spike_skip_sweep.py -- VIX mostly missed these, since most of the worst days had
calm VIX going in).

Cutoffs tested: 09:40, 09:45, 09:50, 10:00 (IC's QQQ entry time and SPX's first GEX
checkpoint) -- anything later risks overlapping with trades already placed.
range_pct = (high-low in [09:30,cutoff]) / open_price * 100 -- same range definition as
fade/trade_fade.py's own opening-range logic, just a different window.
"""
import json
import sqlite3
import backtest_fade_2yr_delay_compare as m

CUTOFFS = ['09:40', '09:45', '09:50', '10:00']


def early_range_pct(und_map, cutoff):
    vals = {t: v for t, v in und_map.items() if '09:30' <= t <= cutoff}
    if not vals:
        return None
    hi = max(v[0] for v in vals.values())
    lo = min(v[1] for v in vals.values())
    open_px = vals[min(vals)][2] if '09:30' not in vals else vals['09:30'][2]
    # use the first available close as a stable denominator
    first_t = min(vals)
    denom = vals[first_t][2]
    return (hi - lo) / denom * 100


def main():
    conn = sqlite3.connect(str(m.DB_PATH))
    d = json.load(open('ic/ic_final_strategy_data.json'))
    trades = d['trades']

    by_day_sym = {}
    for t in trades:
        by_day_sym.setdefault(t['day'], {})[t['symbol']] = by_day_sym.get(t['day'], {}).get(t['symbol'], 0.0) + t['pnl_dollar']
    days = sorted(by_day_sym.keys())

    day_range = {}
    for day in days:
        und = m.load_underlying_minute_map(conn, 'SPX', day)
        if not und:
            continue
        day_range[day] = {ct: early_range_pct(und, ct) for ct in CUTOFFS}
    conn.close()

    covered_days = [d for d in days if d in day_range]
    print(f'{len(covered_days)}/{len(days)} days have SPX 1-min underlying coverage in the DB\n')

    baseline_total = sum(t['pnl_dollar'] for t in trades if t['day'] in covered_days)
    print(f'Baseline over covered days: total=${baseline_total:,.0f}\n')

    for ct in CUTOFFS:
        print(f'=== Skip if [09:30,{ct}] range% > threshold (SPX range used for both SPX/QQQ skip decision) ===')
        print(f"{'thresh':>7} {'days_skipped':>13} {'trades_skipped':>15} {'pnl_given_up':>14} {'new_total':>12} {'delta':>10}")
        for thresh in (0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.50, 0.60):
            skip_days = {d for d in covered_days if day_range[d][ct] is not None and day_range[d][ct] > thresh}
            trades_cov = [t for t in trades if t['day'] in covered_days]
            kept = [t for t in trades_cov if t['day'] not in skip_days]
            skipped_trades = [t for t in trades_cov if t['day'] in skip_days]
            new_total = sum(t['pnl_dollar'] for t in kept)
            given_up = sum(t['pnl_dollar'] for t in skipped_trades)
            delta = new_total - baseline_total
            print(f"{thresh:>7.2f} {len(skip_days):>13} {len(skipped_trades):>15} {given_up:>14,.0f} {new_total:>12,.0f} {delta:>+10,.0f}")
        print()

    # worst days with their early-range context at 09:50
    print('=== Worst 15 days (SPX+QQQ combined), with [09:30,09:50] SPX range% ===')
    worst_by_day = sorted(by_day_sym.items(), key=lambda kv: sum(kv[1].values()))[:15]
    print(f"{'day':>12} {'pnl':>10} {'range%(09:50)':>14}")
    for day, syms in worst_by_day:
        rp = day_range.get(day, {}).get('09:50')
        print(f"{day:>12} {sum(syms.values()):>10,.0f} {rp if rp is not None else float('nan'):>14.3f}")


if __name__ == '__main__':
    main()
