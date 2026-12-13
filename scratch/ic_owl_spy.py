"""
IC backtest for SPY via OWL (same reasoning as ic_owl_extend.py: SPY isn't
in the local sqlite at all, so this is OWL-only, per-contract bars calls).

Config matches QQQ (per user's choice): fixed 10:00 ET entry, no GEX
filter, width 10pt, delta 0.15, $1 strike step (SPY's real increment).
Range: last ~1 month (2026-10-19 .. 2026-11-16).

Reuses the 1m->5m underlying-bars fallback from ic_owl_extend.py (some
evenings have an extreme duplicate-tick storm that exhausts OWL's 5000-bar
response cap before the query reaches back to the 10:00 entry bar -- see
that script's fetch_underlying_bars_robust for the full story).
"""
import sys, time, json
sys.path.insert(0, '.')
from ic_owl_extend import (owl_bars, fetch_underlying_bars_robust, occ_symbol as _occ_symbol_generic,
                            scan_delta_strike, fetch_bars_and_price, bar_at_or_after,
                            RISK_FREE, TARGET_DELTA, ZERO_OUT_THRESH, MULT, ENTRY_TIME_STR)

SYMBOL = 'SPY'
WIDTH = 10.0
STEP = 1.0
OCC_ROOT = 'SPY'


def occ_symbol(day, right, strike):
    yymmdd = day[2:].replace('-', '')
    strike_code = f'{int(round(strike * 1000)):08d}'
    return f'O:{OCC_ROOT}{yymmdd}{right}{strike_code}'


DAYS = ['2026-10-19', '2026-10-20', '2026-10-21', '2026-10-22', '2026-10-23', '2026-10-26',
        '2026-10-27', '2026-10-28', '2026-10-29', '2026-10-30', '2026-11-02', '2026-11-03',
        '2026-11-04', '2026-11-05', '2026-11-06', '2026-11-09', '2026-11-10', '2026-11-11',
        '2026-11-12', '2026-11-13', '2026-11-16']


def run_day(day):
    und_bars = fetch_underlying_bars_robust(SYMBOL, day)
    if not und_bars:
        return None, 'no underlying bars'
    entry_bars = [b for b in und_bars if b['t'].strftime('%H:%M') == ENTRY_TIME_STR]
    if not entry_bars:
        return None, 'no 10:00 bar'
    spot = entry_bars[0]['o']
    entry_t = entry_bars[0]['t']
    close_t = entry_t.replace(hour=16, minute=0, second=0, microsecond=0)
    T = (close_t - entry_t).total_seconds() / (365 * 24 * 3600)

    atm = round(spot / STEP) * STEP

    def scan(right):
        best = None
        direction = 1 if right == 'C' else -1
        k = atm
        import math
        for _ in range(60):
            k += direction * STEP
            occ = occ_symbol(day, right, k)
            bars = owl_bars(occ, day)
            if not bars:
                continue
            b = bar_at_or_after(bars, entry_t)
            if b is None:
                continue
            from ic_owl_extend import implied_vol, bs_delta
            iv = implied_vol(b['c'], spot, k, T, RISK_FREE, right)
            if iv is None:
                continue
            delta = bs_delta(spot, k, T, RISK_FREE, iv, right)
            diff = abs(abs(delta) - TARGET_DELTA)
            if best is None or diff < best[0]:
                best = (diff, k, bars, b['c'])
            if abs(delta) < TARGET_DELTA * 0.3:
                break
        return best

    call_res = scan('C')
    put_res = scan('P')
    if call_res is None or put_res is None:
        return None, 'delta scan failed'
    _, short_call, call_bars, sc_px = call_res
    _, short_put, put_bars, sp_px = put_res

    long_call_k, long_put_k = short_call + WIDTH, short_put - WIDTH

    def fetch(strike, right):
        occ = occ_symbol(day, right, strike)
        bars = owl_bars(occ, day)
        b = bar_at_or_after(bars, entry_t)
        if b is None:
            return None, None
        return bars, b['c']

    lc_bars, lc_px = fetch(long_call_k, 'C')
    lp_bars, lp_px = fetch(long_put_k, 'P')
    if None in (lc_bars, lc_px, lp_bars, lp_px) or not lc_bars or not lp_bars:
        return None, 'long leg missing'

    net_credit = (sc_px - lc_px) + (sp_px - lp_px)
    if net_credit <= 0:
        return None, f'net_credit<=0 ({net_credit:.2f})'

    atm_call_bars, atm_call_px = fetch(atm, 'C')
    atm_put_bars, atm_put_px = fetch(atm, 'P')
    em_pct = None
    if atm_call_px is not None and atm_put_px is not None:
        em_pct = round((atm_call_px + atm_put_px) / spot * 100, 2)

    def to_series(bars):
        return {b['t']: b['c'] for b in bars if b['t'] >= entry_t}
    sc_s, lc_s, sp_s, lp_s = map(to_series, (call_bars, lc_bars, put_bars, lp_bars))
    common_times = sorted(set(sc_s) & set(lc_s) & set(sp_s) & set(lp_s))
    if not common_times:
        return None, 'no common post-entry bars across 4 legs'

    exit_val, exit_reason = None, None
    for t in common_times:
        cost = (sc_s[t] - lc_s[t]) + (sp_s[t] - lp_s[t])
        if cost <= ZERO_OUT_THRESH:
            exit_val, exit_reason = cost, 'zero_out'
            break
    if exit_val is None:
        t_last = common_times[-1]
        exit_val = (sc_s[t_last] - lc_s[t_last]) + (sp_s[t_last] - lp_s[t_last])
        exit_reason = 'eod'

    pnl_dollar = round((net_credit - exit_val) * MULT, 2)
    row = dict(day=day, symbol=SYMBOL, spot=spot, EM_pct=em_pct,
               short_call=short_call, long_call=long_call_k,
               short_put=short_put, long_put=long_put_k,
               net_credit=round(net_credit, 2), exit_val=round(exit_val, 3),
               pnl_pct=round((net_credit - exit_val) / net_credit * 100, 1),
               pnl_dollar=pnl_dollar, hit_target=exit_reason == 'zero_out',
               exit_reason=exit_reason)
    return row, None


if __name__ == '__main__':
    t0 = time.time()
    rows, skipped = [], []
    for day in DAYS:
        row, err = run_day(day)
        if row is None:
            skipped.append((day, err))
            print(f'SPY {day}: SKIPPED ({err})', flush=True)
        else:
            rows.append(row)
            print(f"SPY {day}: entered, net_credit={row['net_credit']:.2f} "
                  f"pnl=${row['pnl_dollar']:+.0f} ({row['exit_reason']})", flush=True)

    with open('ic_owl_spy.json', 'w') as f:
        json.dump({'rows': rows, 'skipped': skipped}, f, indent=2, allow_nan=False)

    n = len(rows)
    if n:
        wins = sum(1 for r in rows if r['pnl_dollar'] > 0)
        total = sum(r['pnl_dollar'] for r in rows)
        worst = min(r['pnl_dollar'] for r in rows)
        gross_p = sum(r['pnl_dollar'] for r in rows if r['pnl_dollar'] > 0)
        gross_l = -sum(r['pnl_dollar'] for r in rows if r['pnl_dollar'] <= 0)
        pf = gross_p / gross_l if gross_l else float('inf')
        print(f"\nSPY: n={n} win={wins/n*100:.1f}% sum$={total:+.0f} worst=${worst:.0f} PF={pf:.2f} "
              f"(skipped {len(skipped)} of {len(DAYS)} days)")
    print('elapsed', time.time() - t0)
