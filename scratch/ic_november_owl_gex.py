"""
Extends ic_november_owl.py's SPX main sleeve with the SAME home-grown volume-proxy
GEX filter used by the local-DB historical backtests (ic_gex_backtest.compute_gex):
same-day cumulative volume x BS gamma, summed over a +/-5% strike band around spot
(call contributions positive, put negative), checked at each of the 5 live
checkpoints (10:00/10:30/11:00/11:30/12:00 ET), entering at the first checkpoint
where it's positive (sticky), skipping the day entirely if it never turns positive
by 12:00 -- i.e. trying to replicate what the *live* main sleeve's GEX gate would
actually have done in November, now that OWL's real-time-only gex_oi can't be
queried for already-expired dates.

Approximation for API-call budget: strikes are sampled at 2x the normal grid step
(10pt instead of 5pt for SPX) across the same +/-5% band -- halves the number of
option contracts fetched per day while keeping the same spatial coverage (far
strikes contribute negligible gamma/volume anyway, so this shouldn't flip the
sign of the aggregate in practice, but it IS an approximation of the project's
usual STRIKE_BAND_PCT=0.05 methodology, not an exact replica).

Only SPX is processed -- matches the current config (USE_GEX = {'SPX': True,
'QQQ': False}); QQQ's main-sleeve result is unchanged from ic_november_owl.py.
Each contract is fetched once per day (full day of 1-min bars, cached) and then
sliced by timestamp for all 5 checkpoints, so this doesn't cost 5x the calls --
it's roughly one chain-fetch pass per day regardless of how many checkpoints are
evaluated.
"""
import sys
import time
import json
import math
from datetime import datetime
from zoneinfo import ZoneInfo
sys.path.insert(0, '.')
import ic_november_owl as m
from ic_lib import bs_gamma, implied_vol

NY = ZoneInfo('America/New_York')
CHECKPOINTS = ['10:00', '10:30', '11:00', '11:30', '12:00']
STRIKE_BAND_PCT = 0.05
STEP_MULT = 2  # 2x the normal grid step, to halve the per-day contract count


def checkpoint_ts_ms(day, hhmm):
    dt = datetime.strptime(f'{day} {hhmm}', '%Y-%m-%d %H:%M').replace(tzinfo=NY)
    return int(dt.timestamp() * 1000)


def chain_contrib(symbol, day, right, strike, checkpoint_ts, spot, T):
    try:
        bars = m.option_bars(symbol, day, right, strike)
    except Exception:
        return 0.0
    relevant = [b for b in bars if b['t'] <= checkpoint_ts]
    if not relevant:
        return 0.0
    relevant.sort(key=lambda b: b['t'])
    last_price = relevant[-1]['c']
    vol = sum(b.get('v', 0) or 0 for b in relevant)
    if vol <= 0 or last_price <= 0:
        return 0.0
    iv = implied_vol(last_price, spot, strike, T, 0.045, right)
    if iv is None:
        return 0.0
    gamma = bs_gamma(spot, strike, T, 0.045, iv)
    sign = 1.0 if right == 'C' else -1.0
    return sign * gamma * vol


def compute_proxy_gex(symbol, day, checkpoint_ts, spot, T):
    step = m.STRIKE_STEP[symbol] * STEP_MULT
    lo, hi = spot * (1 - STRIKE_BAND_PCT), spot * (1 + STRIKE_BAND_PCT)
    strike = math.floor(lo / step) * step
    total = 0.0
    n_contracts = 0
    while strike <= hi:
        for right in ('C', 'P'):
            total += chain_contrib(symbol, day, right, strike, checkpoint_ts, spot, T)
            n_contracts += 1
        strike += step
    return total, n_contracts


def find_gex_positive_entry(symbol, day, und):
    for cp in CHECKPOINTS:
        spot = und.get(cp) or (und[min(und, key=lambda t: abs(m._mins(t) - m._mins(cp)))] if und else None)
        if spot is None:
            continue
        T = (16 * 60 - m._mins(cp)) / (24 * 60) / 365
        checkpoint_ts = checkpoint_ts_ms(day, cp)
        gex, n = compute_proxy_gex(symbol, day, checkpoint_ts, spot, T)
        print(f"  {day} checkpoint {cp}: spot={spot:.2f} gex={gex:+.2f} ({n} contracts probed)", flush=True)
        if gex > 0:
            return cp, spot, gex
    return None


def run():
    symbol = 'SPX'
    rows = []
    for day in m.TRADING_DAYS:
        und = m.underlying_bars(symbol, day)
        if und is None:
            print(f"{symbol} {day}: bad_underlying_data")
            continue
        found = find_gex_positive_entry(symbol, day, und)
        if found is None:
            rows.append({'symbol': symbol, 'day': day, 'status': 'gex_skip'})
            print(f"{symbol} {day} MAIN(GEX): skipped -- GEX never positive by 12:00")
            continue
        entry_time, spot, gex = found
        T = (16 * 60 - m._mins(entry_time)) / (24 * 60) / 365

        call_side = m.build_side(symbol, day, 'C', spot, T, entry_time)
        put_side = m.build_side(symbol, day, 'P', spot, T, entry_time)
        if call_side is None or put_side is None:
            rows.append({'symbol': symbol, 'day': day, 'status': 'strike_probe_failed', 'entry_time': entry_time, 'gex': gex})
            print(f"{symbol} {day} MAIN(GEX): strike_probe_failed at {entry_time}")
            continue
        sc, sc_px, lc, lc_px, call_credit = call_side
        sp, sp_px, lp, lp_px, put_credit = put_side
        net_credit = round(call_credit + put_credit, 2)

        legs = [
            {'right': 'C', 'strike': sc, 'bars': m.option_bars(symbol, day, 'C', sc), 'sign': +1},
            {'right': 'C', 'strike': lc, 'bars': m.option_bars(symbol, day, 'C', lc), 'sign': -1},
            {'right': 'P', 'strike': sp, 'bars': m.option_bars(symbol, day, 'P', sp), 'sign': +1},
            {'right': 'P', 'strike': lp, 'bars': m.option_bars(symbol, day, 'P', lp), 'sign': -1},
        ]
        exit_val, exit_reason, exit_time = m.simulate_exit_generic(day, legs, entry_time, und)
        if exit_val is None:
            rows.append({'symbol': symbol, 'day': day, 'status': 'no_exit_data', 'entry_time': entry_time, 'gex': gex})
            print(f"{symbol} {day} MAIN(GEX): no_exit_data")
            continue
        pnl_dollar = round((net_credit - exit_val) * m.MULT * m.CONTRACTS[symbol], 2)
        row = {
            'status': 'traded', 'symbol': symbol, 'day': day, 'entry_time': entry_time, 'gex': gex, 'spot': spot,
            'short_call': sc, 'long_call': lc, 'short_put': sp, 'long_put': lp,
            'net_credit': net_credit, 'exit_val': exit_val, 'exit_reason': exit_reason,
            'exit_time': exit_time, 'pnl_dollar': pnl_dollar,
            'pnl_pct': round((net_credit - exit_val) / net_credit * 100, 1) if net_credit else None,
            'hit_target': exit_reason == 'zeroed_out',
        }
        rows.append(row)
        print(f"{symbol} {day} MAIN(GEX): entered {entry_time} (gex={gex:+.2f}) credit={net_credit:.2f} "
              f"exit={exit_val:.3f}({exit_reason}) pnl=${pnl_dollar:+.0f}")

    with open('ic_november_owl_gex_main.json', 'w') as f:
        json.dump(rows, f, indent=2)

    traded = [r for r in rows if r['status'] == 'traded']
    skipped = [r for r in rows if r['status'] == 'gex_skip']
    print(f"\n{len(traded)} traded, {len(skipped)} gex-skipped, {len(rows) - len(traded) - len(skipped)} other, of {len(rows)} days")
    if traded:
        n = len(traded)
        wins = [r for r in traded if r['pnl_dollar'] > 0]
        gp = sum(r['pnl_dollar'] for r in wins)
        gl = -sum(r['pnl_dollar'] for r in traded if r['pnl_dollar'] <= 0)
        pf = gp / gl if gl else float('inf')
        total = sum(r['pnl_dollar'] for r in traded)
        worst = min(r['pnl_dollar'] for r in traded)
        print(f"SPX MAIN (GEX-filtered, checkpoint escalation): n={n} win={len(wins)/n*100:.1f}% "
              f"sum$={total:+.0f} worst=${worst:.0f} PF={pf:.2f}")


if __name__ == '__main__':
    t0 = time.time()
    run()
    print('elapsed', time.time() - t0)
