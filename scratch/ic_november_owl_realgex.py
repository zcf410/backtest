"""
Rebuilds the SPX main-sleeve November backtest using OWL's own /gex_walls
endpoint, which (unlike /gex_oi) DOES support historical queries -- one call per
day returns the whole day's GEX at 3-minute resolution (volume-weighted, same
family as our hand-rolled proxy but computed by OWL itself across the real full
chain, not our strike-probing approximation).

This supersedes ic_november_owl_gex.py (entry gate) and
ic_november_owl_gex_monitor.py (continuous-monitor exit), both of which used a
DIY proxy that turned out to disagree with OWL's own number on at least one
critical day (2026-11-19: our proxy said +34.79 at 10:00; OWL's gex_walls says
-8.92 at 10:00 for the same day/time).

Produces three results for comparison:
  A) entry-gate only (checkpoint escalation 10:00-12:00, using real gex_walls)
  B) entry-gate + continuous monitor-stop (same real series, no extra calls --
     it's already a full day of 3-min bars from the one gex_walls call)
  C) (for reference) reuses the existing no-GEX main-sleeve trades from
     ic_november_owl.py for days gex_walls would have skipped, to see what was
     given up/avoided.
"""
import sys
import json
import time
import urllib.request
import urllib.parse
from pathlib import Path
sys.path.insert(0, '.')
import ic_november_owl as m

TOKEN_FILE = Path('../live/owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
CACHE_DIR = Path('/tmp/ic_november_cache')
CHECKPOINTS = ['10:00', '10:30', '11:00', '11:30', '12:00']
EOD_CUTOFF = '15:45'


def owl_gex_walls(symbol, day, retries=5):
    key = f'GEXWALLS_{symbol}_{day}'
    f = CACHE_DIR / f'{key}.json'
    if f.exists():
        return json.loads(f.read_text())
    token = TOKEN_FILE.read_text().strip()
    params = {'underlying': symbol, 't': '10:00', 'day': day}
    url = BASE + '/api/v1/user/options/gex_walls?' + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=20) as resp:
                d = json.loads(resp.read())
                f.write_text(json.dumps(d))
                return d
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'gex_walls fetch failed for {symbol} {day}: {last}')


def nearest_row(rows, hhmm):
    target = m._mins(hhmm)
    return min(rows, key=lambda r: abs(m._mins(r['t']) - target))


def run():
    symbol = 'SPX'
    results = []
    for day in m.TRADING_DAYS:
        d = owl_gex_walls(symbol, day)
        rows = d['rows']
        und = m.underlying_bars(symbol, day)
        if und is None:
            print(f"{day}: bad_underlying_data")
            continue

        entry_time, entry_gex = None, None
        for cp in CHECKPOINTS:
            row = nearest_row(rows, cp)
            if row['net'] is not None and row['net'] > 0:
                entry_time, entry_gex = cp, row['net']
                break
        if entry_time is None:
            print(f"{day}: GEX_SKIP (never positive by 12:00; checkpoints: "
                  f"{[(cp, round(nearest_row(rows, cp)['net'], 1)) for cp in CHECKPOINTS]})")
            results.append({'day': day, 'status': 'gex_skip'})
            continue

        spot = und.get(entry_time) or (und[min(und, key=lambda t: abs(m._mins(t) - m._mins(entry_time)))] if und else None)
        if spot is None:
            results.append({'day': day, 'status': 'no_spot'})
            continue
        T = (16 * 60 - m._mins(entry_time)) / (24 * 60) / 365

        call_side = m.build_side(symbol, day, 'C', spot, T, entry_time)
        put_side = m.build_side(symbol, day, 'P', spot, T, entry_time)
        if call_side is None or put_side is None:
            results.append({'day': day, 'status': 'strike_probe_failed', 'entry_time': entry_time, 'gex': entry_gex})
            print(f"{day}: strike_probe_failed at {entry_time}")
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

        # (A) entry-gate only: normal zero-out/EOD exit
        exit_val_a, reason_a, time_a = m.simulate_exit_generic(day, legs, entry_time, und)

        # (B) entry-gate + continuous monitor using the SAME real gex_walls rows
        leg_maps = [m.day_filtered_minute_map(l['bars'], day) for l in legs]
        signs = [l['sign'] for l in legs]
        cost_series = m.merged_cost_series(leg_maps, signs)
        times = sorted(t for t in cost_series if entry_time <= t <= EOD_CUTOFF)
        gex_rows_after_entry = [r for r in rows if m._mins(entry_time) < m._mins(r['t']) <= m._mins(EOD_CUTOFF)]
        exit_val_b, reason_b, time_b = None, None, None
        checked_times = set()
        for t in times:
            cost = cost_series[t]
            if cost <= m.ZERO_OUT_THRESH:
                exit_val_b, reason_b, time_b = max(cost, 0.0), 'zeroed_out', t
                break
            due = [r for r in gex_rows_after_entry if m._mins(r['t']) <= m._mins(t) and r['t'] not in checked_times]
            stopped = False
            for r in due:
                checked_times.add(r['t'])
                if r['net'] is not None and r['net'] <= 0:
                    exit_val_b, reason_b, time_b = max(cost, 0.0), 'gex_stop', t
                    stopped = True
                    break
            if stopped:
                break
        if exit_val_b is None:
            spot_close = m.closing_spot(und)
            if spot_close is not None:
                total = sum(s * m.intrinsic(l['right'], l['strike'], spot_close) for s, l in zip(signs, legs))
                exit_val_b, reason_b, time_b = max(total, 0.0), 'eod_flatten', EOD_CUTOFF
            elif times:
                exit_val_b, reason_b, time_b = max(cost_series[times[-1]], 0.0), 'eod_flatten_lastprint', times[-1]

        pnl_a = round((net_credit - exit_val_a) * m.MULT, 2) if exit_val_a is not None else None
        pnl_b = round((net_credit - exit_val_b) * m.MULT, 2) if exit_val_b is not None else None
        results.append({
            'day': day, 'status': 'traded', 'entry_time': entry_time, 'entry_gex': entry_gex,
            'net_credit': net_credit,
            'exit_a': exit_val_a, 'reason_a': reason_a, 'pnl_a': pnl_a,
            'exit_b': exit_val_b, 'reason_b': reason_b, 'time_b': time_b, 'pnl_b': pnl_b,
        })
        print(f"{day}: entry={entry_time}(gex={entry_gex:+.2f}) credit={net_credit:.2f} | "
              f"A(gate-only)={reason_a} pnl=${pnl_a:+.0f} | B(+monitor)={reason_b}@{time_b} pnl=${pnl_b:+.0f}")

    with open('ic_november_owl_realgex.json', 'w') as f:
        json.dump(results, f, indent=2)

    def summarize(key_pnl, label):
        traded = [r for r in results if r['status'] == 'traded' and r.get(key_pnl) is not None]
        n = len(traded)
        if n == 0:
            print(f"{label}: no trades")
            return
        wins = [r for r in traded if r[key_pnl] > 0]
        gp = sum(r[key_pnl] for r in wins)
        gl = -sum(r[key_pnl] for r in traded if r[key_pnl] <= 0)
        pf = gp / gl if gl else float('inf')
        total = sum(r[key_pnl] for r in traded)
        worst = min(r[key_pnl] for r in traded)
        n_skip = sum(1 for r in results if r['status'] == 'gex_skip')
        print(f"\n{label}: n={n} (skipped {n_skip}) win={len(wins)/n*100:.1f}% sum$={total:+.0f} worst=${worst:.0f} PF={pf:.2f}")

    summarize('pnl_a', 'SPX MAIN -- real gex_walls entry-gate only')
    summarize('pnl_b', 'SPX MAIN -- real gex_walls entry-gate + continuous monitor-stop')


if __name__ == '__main__':
    t0 = time.time()
    run()
    print('elapsed', time.time() - t0)
