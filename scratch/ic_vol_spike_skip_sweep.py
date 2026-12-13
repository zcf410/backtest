"""
Tests whether a VIX-based "vol-spike skip" rule would have improved IC's 984-trade,
519-day backtest (ic/ic_final_strategy_data.json, 2024-10-16 to 2026-11-13). Decision
must use information available BEFORE entry, so every rule here keys off VIX's prior
trading day's close (vix(t-1)) -- never same-day, which the bot wouldn't have yet when
it enters at 10:00-12:00 ET.

Two rule families:
  level  -- skip if vix(t-1) > threshold
  spike  -- skip if vix(t-1) is up >X% from vix(t-2) (a jump the day before entry)
A trade's symbol (SPX vs QQQ) shares the same day/VIX decision -- both get skipped
together, since this is a single account-level regime filter, not per-symbol.
"""
import bisect
import json

vix = json.load(open('/tmp/vix_daily.json'))
vix_map = {v['day']: v['c'] for v in vix}
vix_days = sorted(vix_map.keys())


def vix_lag(day, n=1):
    pos = bisect.bisect_left(vix_days, day)
    if pos - n < 0:
        return None
    return vix_map[vix_days[pos - n]]


def main():
    d = json.load(open('ic/ic_final_strategy_data.json'))
    trades = d['trades']
    days = sorted(set(t['day'] for t in trades))

    baseline_total = sum(t['pnl_dollar'] for t in trades)
    print(f'Baseline (no filter): {len(trades)} trades, {len(days)} days, total=${baseline_total:,.0f}\n')

    print('=== LEVEL rule: skip if VIX(t-1) > threshold ===')
    print(f"{'thresh':>7} {'days_skipped':>13} {'trades_skipped':>15} {'pnl_given_up':>14} {'new_total':>12} {'delta':>10}")
    for thresh in (20, 22, 24, 25, 26, 28, 30, 32, 35):
        skip_days = {day for day in days if (v := vix_lag(day, 1)) is not None and v > thresh}
        kept = [t for t in trades if t['day'] not in skip_days]
        skipped_trades = [t for t in trades if t['day'] in skip_days]
        new_total = sum(t['pnl_dollar'] for t in kept)
        given_up = sum(t['pnl_dollar'] for t in skipped_trades)
        delta = new_total - baseline_total
        print(f"{thresh:>7} {len(skip_days):>13} {len(skipped_trades):>15} {given_up:>14,.0f} {new_total:>12,.0f} {delta:>+10,.0f}")

    print('\n=== SPIKE rule: skip if VIX(t-1) up >X% from VIX(t-2) ===')
    print(f"{'pct':>7} {'days_skipped':>13} {'trades_skipped':>15} {'pnl_given_up':>14} {'new_total':>12} {'delta':>10}")
    for pct in (5, 8, 10, 12, 15, 20, 25):
        skip_days = set()
        for day in days:
            v1, v2 = vix_lag(day, 1), vix_lag(day, 2)
            if v1 is not None and v2 is not None and (v1 / v2 - 1) * 100 > pct:
                skip_days.add(day)
        kept = [t for t in trades if t['day'] not in skip_days]
        skipped_trades = [t for t in trades if t['day'] in skip_days]
        new_total = sum(t['pnl_dollar'] for t in kept)
        given_up = sum(t['pnl_dollar'] for t in skipped_trades)
        delta = new_total - baseline_total
        print(f"{pct:>7} {len(skip_days):>13} {len(skipped_trades):>15} {given_up:>14,.0f} {new_total:>12,.0f} {delta:>+10,.0f}")

    # Worst 15 days by pnl, with their VIX(t-1)/VIX(t-2) context, to see how many any
    # given threshold would actually catch
    print('\n=== Worst 15 days (combined symbols), with VIX context ===')
    by_day = {}
    for t in trades:
        by_day.setdefault(t['day'], 0.0)
        by_day[t['day']] += t['pnl_dollar']
    worst = sorted(by_day.items(), key=lambda kv: kv[1])[:15]
    print(f"{'day':>12} {'pnl':>10} {'vix(t-1)':>9} {'vix(t-2)':>9} {'chg%':>7}")
    for day, pnl in worst:
        v1, v2 = vix_lag(day, 1), vix_lag(day, 2)
        chg = None if not v1 or not v2 else (v1 / v2 - 1) * 100
        print(f"{day:>12} {pnl:>10,.0f} {v1 if v1 else float('nan'):>9.2f} {v2 if v2 else float('nan'):>9.2f} {chg if chg is not None else float('nan'):>7.1f}")


if __name__ == '__main__':
    main()
