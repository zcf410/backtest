"""
Third vol-regime signal for the same dynamic-width idea (narrow wings to
cap tail loss -- see ic_dynamic_width.py / ic_dynamic_width_iv.py for the
two that already failed): TODAY's own early-session range, not a multi-day
trailing average and not the options market's priced-in IV.

Signal: (high-low) of the 09:30-10:00 bars (30 min, strictly before any
possible entry time -- QQQ enters at 10:00 itself, SPX's earliest checkpoint
is also 10:00) as a % of the 09:30 open. Ranked against the EXPANDING
history of this same metric for all PRIOR days (no lookahead). > 75th
percentile -> narrow width (SPX 25pt, QQQ 5pt); otherwise unchanged
(SPX 50pt, QQQ 10pt). Delta stays fixed at 0.15.

Rationale: intraday range has been observed to persist more than it mean-
reverts (a choppy first 30 min tends to stay choppy), so this is a same-day,
not multi-day-lagged, read on whether today specifically looks turbulent --
genuinely different information from both the trailing-realized-vol and
the IV/EM_pct signals already tested.
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_gex_backtest import compute_gex, CHECKPOINTS as GEX_CHECKPOINTS
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

WIDTH_NORMAL = {'SPX': 50.0, 'QQQ': 10.0}
WIDTH_HIGH_VOL = {'SPX': 25.0, 'QQQ': 5.0}
USE_GEX = {'SPX': True, 'QQQ': False}
BURN_IN = 60
HI_PCT = 0.75
MORNING_START, MORNING_END = '09:30', '10:00'  # [start, end) -- strictly before any entry time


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


def build_morning_regime(und):
    daily = und.groupby('day').agg(o=('o', 'first')).reset_index()
    morning_hi_lo = []
    for day in daily.day:
        day_df = und[und.day == day]
        morning = day_df[(day_df.t.dt.strftime('%H:%M') >= MORNING_START) & (day_df.t.dt.strftime('%H:%M') < MORNING_END)]
        if morning.empty:
            morning_hi_lo.append(None)
        else:
            morning_hi_lo.append(morning.h.max() - morning.l.min())
    daily['morning_range'] = morning_hi_lo
    daily['morning_range_pct'] = daily.morning_range / daily.o * 100
    daily = daily.sort_values('day').reset_index(drop=True)

    regime = {}
    history = []
    for _, row in daily.iterrows():
        day, v = row['day'], row['morning_range_pct']
        if v is None or pd.isna(v) or len(history) < BURN_IN:
            regime[day] = 'normal'
        else:
            pct_rank = sum(1 for h in history if h <= v) / len(history)
            regime[day] = 'narrow' if pct_rank > HI_PCT else 'normal'
        if v is not None and not pd.isna(v):
            history.append(v)
    return regime


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        regime = build_morning_regime(und)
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
            tier = regime.get(day, 'normal')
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
            rows.append({'day': day, 'symbol': symbol, 'width_tier': tier, 'width': ic_final.WIDTH, **pos,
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
    df.to_csv('ic_dynamic_width_morning.csv', index=False)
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
