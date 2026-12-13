"""
Dynamic WIDTH variant of the main IC strategy (Sleeve A): same entry gating
(SPX GEX-checkpoint, QQQ fixed 10:00), same delta target (fixed 0.15 -- the
dynamic-delta variant already tested and rejected, see ic_dynamic_delta.py),
same zero-out/EOD exit. The only change: wing WIDTH narrows during an
elevated trailing-realized-vol regime, to directly cap the worst-day loss
instead of trying (and failing, per ic_dynamic_delta.py) to avoid being
touched at all.

Same vol signal as ic_dynamic_delta.py: trailing 10-day average daily
range%, shift(1) to avoid lookahead, ranked against the expanding history
of prior days only.

Width tiers (by that day's expanding percentile rank):
  > 75th pct (elevated trailing vol) -> HALF width (SPX 25pt, QQQ 5pt)
  otherwise                          -> unchanged default (SPX 50pt, QQQ 10pt)
No "low vol -> wider than 50/10" tier: the original width grid search only
validated up to 50pt (SPX) / already-chosen 10pt (QQQ) -- going wider than
that is untested territory, so this only touches the side being tested
(narrowing in bad regimes), not extrapolated into unvalidated range.
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_gex_backtest import compute_gex, CHECKPOINTS as GEX_CHECKPOINTS
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame
from ic_dynamic_delta import build_vol_regime, BURN_IN, LOOKBACK, HI_PCT

WIDTH_NORMAL = {'SPX': 50.0, 'QQQ': 10.0}
WIDTH_HIGH_VOL = {'SPX': 25.0, 'QQQ': 5.0}
USE_GEX = {'SPX': True, 'QQQ': False}


def find_gex_positive_entry(day_df, odf):
    for cp in GEX_CHECKPOINTS:
        bars = day_df.between_time(cp, cp)
        if bars.empty:
            continue
        spot, t = bars.iloc[0]['o'], bars.index[0]
        gex = compute_gex(spot, t, odf)
        if gex is not None and gex > 0:
            return t, spot, gex
    return None


def build_width_regime(und):
    """Reuses build_vol_regime's delta-tier machinery, just reinterprets the
    high-vol tier (originally delta 0.10) as "narrow width" instead."""
    delta_regime = build_vol_regime(und)
    return {day: ('narrow' if delta == 0.10 else 'normal') for day, delta in delta_regime.items()}


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        regime = build_width_regime(und)
        days = sorted(und.day.unique())
        n_done = 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue

            if USE_GEX[symbol]:
                found = find_gex_positive_entry(day_df, odf)
                if found is None:
                    continue
                entry_t, spot, _ = found
            else:
                bars = day_df.between_time('10:00', '10:00')
                if bars.empty:
                    continue
                spot, entry_t = bars.iloc[0]['o'], bars.index[0]

            entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)
            tier = regime[day]
            ic_final.WIDTH = WIDTH_HIGH_VOL[symbol] if tier == 'narrow' else WIDTH_NORMAL[symbol]
            pos = build_entry(symbol, day, spot, entry_t, entry_ts, odf)
            if pos is None:
                continue
            m = fetch_merged_path(con, symbol, day, entry_ts, pos)
            if m is None or m.empty:
                continue

            hit = m[m.ic_cost <= ZERO_OUT_THRESH]
            if len(hit):
                exit_val, exit_reason = hit.iloc[0]['ic_cost'], 'zero_out'
            else:
                exit_val, exit_reason = m.iloc[-1]['ic_cost'], 'eod'
            pnl_dollar = (pos['net_credit'] - exit_val) * MULT
            rows.append({'day': day, 'symbol': symbol, 'width_tier': tier,
                         'width': ic_final.WIDTH, **pos,
                         'exit_val': exit_val, 'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar,
                         'pnl_pct': (pos['net_credit'] - exit_val) / pos['net_credit'] * 100,
                         'hit_target': exit_reason == 'zero_out'})
            n_done += 1
            if n_done % 100 == 0:
                print(f'{symbol} {day}: {n_done} done', flush=True)
        print(f'{symbol} TOTAL: {n_done} entries of {len(days)} days', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_dynamic_width.csv', index=False)
    for sym in ('SPX', 'QQQ'):
        d = df[df.symbol == sym]
        n = len(d)
        gross_p = d.pnl_dollar[d.pnl_dollar > 0].sum()
        gross_l = -d.pnl_dollar[d.pnl_dollar < 0].sum()
        pf = gross_p / gross_l if gross_l else float('inf')
        print(f"\n=== {sym} (n={n}) ===")
        print(f"  win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} "
              f"worst=${d.pnl_dollar.min():.0f} PF={pf:.2f}")
        print('  width tier counts:', d.width_tier.value_counts().to_dict())
        for tier in ('narrow', 'normal'):
            ds = d[d.width_tier == tier]
            if len(ds):
                gp = ds.pnl_dollar[ds.pnl_dollar > 0].sum()
                gl = -ds.pnl_dollar[ds.pnl_dollar < 0].sum()
                pf2 = gp / gl if gl else float('inf')
                print(f'    {tier:7s}: n={len(ds)} win={(ds.pnl_dollar>0).mean()*100:.1f}% '
                      f'sum$={ds.pnl_dollar.sum():+.0f} worst=${ds.pnl_dollar.min():.0f} PF={pf2:.2f}')
    print('\nelapsed', time.time() - t0)
