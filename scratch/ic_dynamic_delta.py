"""
Dynamic delta variant of the main IC strategy (Sleeve A): same entry gating
(SPX GEX-checkpoint, QQQ fixed 10:00), same width (SPX 50pt/QQQ 10pt), same
zero-out/EOD exit -- the ONLY change is the short-strike delta target, which
now adapts to each symbol's own trailing realized-volatility regime instead
of being fixed at 0.15.

Vol signal: trailing 10-trading-day average daily range% ((high-low)/open),
computed using only days STRICTLY BEFORE today (shift(1), so no lookahead
on today's own realization). That trailing value is then ranked against the
EXPANDING history of all such trailing values seen so far (again, only
days before today) -- an expanding percentile, not a fixed-sample one, so
this is backtestable day-by-day exactly as a live bot would compute it.

Delta tiers (by that day's expanding percentile rank):
  > 75th pct (elevated trailing vol) -> delta 0.10 (further OTM, safer)
  < 25th pct (quiet trailing vol)    -> delta 0.20 (closer, more credit)
  otherwise                          -> delta 0.15 (unchanged default)
First 60 days (not enough history for a meaningful percentile) use 0.15.
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_gex_backtest import compute_gex, CHECKPOINTS as GEX_CHECKPOINTS
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

WIDTH_BY_SYM = {'SPX': 50.0, 'QQQ': 10.0}
USE_GEX = {'SPX': True, 'QQQ': False}
BURN_IN = 60
LOOKBACK = 10
HI_PCT, LO_PCT = 0.75, 0.25
DELTA_HIGH_VOL, DELTA_NORMAL, DELTA_LOW_VOL = 0.10, 0.15, 0.20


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


def build_vol_regime(und):
    daily = und.groupby('day').agg(o=('o', 'first'), h=('h', 'max'), l=('l', 'min')).reset_index()
    daily = daily.sort_values('day').reset_index(drop=True)
    daily['range_pct'] = (daily.h - daily.l) / daily.o * 100
    daily['trailing10'] = daily.range_pct.rolling(LOOKBACK).mean().shift(1)

    regime = {}  # day -> target_delta
    history = []  # trailing10 values for days strictly before the current one
    for _, row in daily.iterrows():
        day, tv = row['day'], row['trailing10']
        if pd.isna(tv) or len(history) < BURN_IN:
            regime[day] = DELTA_NORMAL
        else:
            pct_rank = sum(1 for h in history if h <= tv) / len(history)
            if pct_rank > HI_PCT:
                regime[day] = DELTA_HIGH_VOL
            elif pct_rank < LO_PCT:
                regime[day] = DELTA_LOW_VOL
            else:
                regime[day] = DELTA_NORMAL
        if not pd.isna(tv):
            history.append(tv)
    return regime


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        ic_final.WIDTH = WIDTH_BY_SYM[symbol]
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        regime = build_vol_regime(und)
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
            ic_final.TARGET_DELTA = regime[day]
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
            rows.append({'day': day, 'symbol': symbol, 'target_delta': regime[day], **pos,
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
    df.to_csv('ic_dynamic_delta.csv', index=False)
    for sym in ('SPX', 'QQQ'):
        d = df[df.symbol == sym]
        n = len(d)
        gross_p = d.pnl_dollar[d.pnl_dollar > 0].sum()
        gross_l = -d.pnl_dollar[d.pnl_dollar < 0].sum()
        pf = gross_p / gross_l if gross_l else float('inf')
        print(f"\n=== {sym} (n={n}) ===")
        print(f"  win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} "
              f"worst=${d.pnl_dollar.min():.0f} PF={pf:.2f}")
        print('  delta tier counts:', d.target_delta.value_counts().to_dict())
        for delta in (0.10, 0.15, 0.20):
            ds = d[d.target_delta == delta]
            if len(ds):
                gp = ds.pnl_dollar[ds.pnl_dollar > 0].sum()
                gl = -ds.pnl_dollar[ds.pnl_dollar < 0].sum()
                pf2 = gp / gl if gl else float('inf')
                print(f'    delta={delta}: n={len(ds)} win={(ds.pnl_dollar>0).mean()*100:.1f}% '
                      f'sum$={ds.pnl_dollar.sum():+.0f} PF={pf2:.2f}')
    print('\nelapsed', time.time() - t0)
