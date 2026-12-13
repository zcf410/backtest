"""
Extends ic_november_owl_gex.py's SPX main-sleeve result: for each of the 17 days
that actually entered (checkpoint-escalation GEX gate positive at/by 12:00), keep
the SAME entry (time/strikes/credit) but add a NEW exit rule -- continuously
monitor the same home-grown proxy GEX every MONITOR_STEP_MIN minutes after entry,
and force-flatten the position at the first check where it's gone <=0, instead of
only checking GEX once at entry. Zero-out take-profit (<=$0.01) still applies
continuously in between GEX checks, same as before -- whichever rule fires first,
in time order, decides the exit.

This directly tests 2026-11-19: GEX was positive at the 10:00 entry checkpoint
(+34.79) but the day still produced a full-width max loss by EOD -- the open
question is whether GEX subsequently went negative intraday, early enough that a
monitoring-based stop would have gotten out before the damage was done.

Reuses ic_november_owl's cached option bars (already fetched during the prior two
runs) -- recomputing the proxy GEX at additional times is just re-slicing those
same cached series by a different timestamp cutoff, no new OWL calls except for
any strike that drifts outside the originally-cached +/-5% band as spot moves
intraday (handled transparently by chain_contrib's existing per-strike fetch).
"""
import sys
import json
import time
sys.path.insert(0, '.')
import ic_november_owl as m
import ic_november_owl_gex as g

MONITOR_STEP_MIN = 10
EOD_CUTOFF = '15:45'


def build_legs(symbol, day, r):
    return [
        {'right': 'C', 'strike': r['short_call'], 'bars': m.option_bars(symbol, day, 'C', r['short_call']), 'sign': +1},
        {'right': 'C', 'strike': r['long_call'], 'bars': m.option_bars(symbol, day, 'C', r['long_call']), 'sign': -1},
        {'right': 'P', 'strike': r['short_put'], 'bars': m.option_bars(symbol, day, 'P', r['short_put']), 'sign': +1},
        {'right': 'P', 'strike': r['long_put'], 'bars': m.option_bars(symbol, day, 'P', r['long_put']), 'sign': -1},
    ]


def monitor_exit(symbol, day, legs, entry_time, und):
    leg_maps = [m.day_filtered_minute_map(l['bars'], day) for l in legs]
    signs = [l['sign'] for l in legs]
    cost_series = m.merged_cost_series(leg_maps, signs)
    times = sorted(t for t in cost_series if entry_time <= t <= EOD_CUTOFF)
    if not times:
        return None, 'no_data', None, None

    entry_min = m._mins(entry_time)
    eod_min = m._mins(EOD_CUTOFF)
    marks = []
    t_ = entry_min + MONITOR_STEP_MIN
    while t_ <= eod_min:
        marks.append(t_)
        t_ += MONITOR_STEP_MIN
    checked = set()

    for t in times:
        cost = cost_series[t]
        if cost <= m.ZERO_OUT_THRESH:
            return max(cost, 0.0), 'zeroed_out', t, None
        tm = m._mins(t)
        due = sorted(mk for mk in marks if mk <= tm and mk not in checked)
        for mk in due:
            checked.add(mk)
            hh = f"{mk // 60:02d}:{mk % 60:02d}"
            spot = und.get(hh) or (und[min(und, key=lambda tt: abs(m._mins(tt) - mk))] if und else None)
            if spot is None:
                continue
            Tg = (16 * 60 - mk) / (24 * 60) / 365
            ts_ms = g.checkpoint_ts_ms(day, hh)
            gex, _ = g.compute_proxy_gex(symbol, day, ts_ms, spot, Tg)
            if gex <= 0:
                return max(cost, 0.0), 'gex_stop', t, (hh, gex)

    spot = m.closing_spot(und)
    if spot is None:
        t = times[-1]
        return max(cost_series[t], 0.0), 'eod_flatten_lastprint', t, None
    total = sum(s * m.intrinsic(l['right'], l['strike'], spot) for s, l in zip(signs, legs))
    return max(total, 0.0), 'eod_flatten', EOD_CUTOFF, None


def run():
    symbol = 'SPX'
    base = json.load(open('ic_november_owl_gex_main.json'))
    traded = [r for r in base if r['status'] == 'traded']
    rows = []
    for r in traded:
        day = r['day']
        entry_time = r['entry_time']
        net_credit = r['net_credit']
        und = m.underlying_bars(symbol, day)
        legs = build_legs(symbol, day, r)
        exit_val, exit_reason, exit_time, gex_info = monitor_exit(symbol, day, legs, entry_time, und)
        if exit_val is None:
            print(f"{day}: no_data")
            continue
        pnl_dollar = round((net_credit - exit_val) * m.MULT * m.CONTRACTS[symbol], 2)
        row = {
            'day': day, 'entry_time': entry_time, 'net_credit': net_credit,
            'exit_val': exit_val, 'exit_reason': exit_reason, 'exit_time': exit_time,
            'gex_stop_info': gex_info, 'pnl_dollar': pnl_dollar,
            'old_exit_reason': r['exit_reason'], 'old_pnl_dollar': r['pnl_dollar'],
        }
        rows.append(row)
        tag = f" GEX_STOP@{gex_info[0]}(gex={gex_info[1]:+.1f})" if gex_info else ""
        print(f"{day}: entry={entry_time} credit={net_credit:.2f} exit={exit_val:.3f}({exit_reason}){tag} "
              f"pnl=${pnl_dollar:+.0f} (was ${r['pnl_dollar']:+.0f} {r['exit_reason']})")

    with open('ic_november_owl_gex_monitor.json', 'w') as f:
        json.dump(rows, f, indent=2)

    n = len(rows)
    wins = [x for x in rows if x['pnl_dollar'] > 0]
    gp = sum(x['pnl_dollar'] for x in wins)
    gl = -sum(x['pnl_dollar'] for x in rows if x['pnl_dollar'] <= 0)
    pf = gp / gl if gl else float('inf')
    total = sum(x['pnl_dollar'] for x in rows)
    worst = min(x['pnl_dollar'] for x in rows)
    n_stopped = sum(1 for x in rows if x['exit_reason'] == 'gex_stop')
    print(f"\nSPX MAIN (GEX entry-gate + continuous GEX monitor-stop): n={n} win={len(wins)/n*100:.1f}% "
          f"sum$={total:+.0f} worst=${worst:.0f} PF={pf:.2f} ({n_stopped} days stopped out by GEX turning negative)")


if __name__ == '__main__':
    t0 = time.time()
    run()
    print('elapsed', time.time() - t0)
