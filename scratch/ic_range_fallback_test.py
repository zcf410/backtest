import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_gex_backtest import compute_gex, CHECKPOINTS as GEX_CHECKPOINTS
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

# SPX only -- QQQ's live entry doesn't use GEX at all, so this new fallback rule is moot there.
SYMBOL = 'SPX'
ic_final.WIDTH = 50.0

RANGE_START, RANGE_END = "09:30", "11:00"
FALLBACK_CHECK_TIME = "11:10"
LATE_GEX_CHECKPOINTS = ["11:30", "12:00"]   # unchanged fallback if range DID break out


def find_entry(day_df, odf, use_range_fallback):
    """Returns (entry_t, spot, reason) or None. reason in {gex_positive, range_fallback}."""
    # Step 1: original GEX checkpoints 10:00/10:30/11:00
    for cp in GEX_CHECKPOINTS[:3]:
        bars = day_df.between_time(cp, cp)
        if bars.empty:
            continue
        spot, t = bars.iloc[0]['o'], bars.index[0]
        gex = compute_gex(spot, t, odf)
        if gex is not None and gex > 0:
            return t, spot, 'gex_positive'

    if use_range_fallback:
        window = day_df.between_time(RANGE_START, RANGE_END)
        if not window.empty:
            range_hi, range_lo = window['h'].max(), window['l'].min()
            bars_fb = day_df.between_time(FALLBACK_CHECK_TIME, FALLBACK_CHECK_TIME)
            if not bars_fb.empty:
                t_fb = bars_fb.index[0]
                spot_fb = bars_fb.iloc[0]['o']
                post_range = day_df.between_time(RANGE_END, FALLBACK_CHECK_TIME)
                broke_out = (not post_range.empty) and (
                    post_range['h'].max() > range_hi or post_range['l'].min() < range_lo)
                if not broke_out:
                    return t_fb, spot_fb, 'range_fallback'

    # Step 3: late GEX checkpoints (unchanged fallback -- only reached if range DID break out,
    # or didn't use the range fallback at all)
    for cp in LATE_GEX_CHECKPOINTS:
        bars = day_df.between_time(cp, cp)
        if bars.empty:
            continue
        spot, t = bars.iloc[0]['o'], bars.index[0]
        gex = compute_gex(spot, t, odf)
        if gex is not None and gex > 0:
            return t, spot, 'gex_positive'
    return None


def run_variant(con, use_range_fallback):
    und = load_underlying(con, SYMBOLS[SYMBOL]['und_sym'])
    days = sorted(und.day.unique())
    rows = []
    n_skipped = 0
    for day in days:
        day_df = und[und.day == day].set_index('t')
        odf = day_opt_frame(con, day, SYMBOLS[SYMBOL]['opt_prefix'])
        if odf.empty:
            continue
        found = find_entry(day_df, odf, use_range_fallback)
        if found is None:
            n_skipped += 1
            continue
        entry_t, spot, reason = found
        entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)
        pos = build_entry(SYMBOL, day, spot, entry_t, entry_ts, odf)
        if pos is None:
            continue
        m = fetch_merged_path(con, SYMBOL, day, entry_ts, pos)
        if m is None or m.empty:
            continue
        hit = m[m.ic_cost <= ZERO_OUT_THRESH]
        if len(hit):
            exit_val, exit_reason = hit.iloc[0]['ic_cost'], 'zero_out'
        else:
            exit_val, exit_reason = m.iloc[-1]['ic_cost'], 'eod'
        pnl_dollar = (pos['net_credit'] - exit_val) * MULT
        rows.append(dict(day=day, entry_time=entry_t.strftime('%H:%M'), entry_reason=reason,
                          net_credit=pos['net_credit'], exit_val=exit_val, exit_reason=exit_reason,
                          pnl_dollar=pnl_dollar))
    return pd.DataFrame(rows), n_skipped, len(days)


def summarize(label, df, n_skipped, n_days):
    gross_p = df.pnl_dollar[df.pnl_dollar > 0].sum()
    gross_l = -df.pnl_dollar[df.pnl_dollar < 0].sum()
    pf = gross_p / gross_l if gross_l else float('inf')
    print(f"=== {label} ===")
    print(f"  n={len(df)} (skipped {n_skipped} of {n_days} days, gex never positive & no fallback entry)")
    print(f"  win={(df.pnl_dollar>0).mean()*100:.1f}% sum$={df.pnl_dollar.sum():+.0f} "
          f"avg/trade=${df.pnl_dollar.mean():.1f} worst=${df.pnl_dollar.min():.0f} PF={pf:.2f}")
    if 'entry_reason' in df.columns:
        print('  entry reason counts:', df.entry_reason.value_counts().to_dict())
        print('  entry time counts:', df.entry_time.value_counts().sort_index().to_dict())


if __name__ == '__main__':
    t0 = time.time()
    con = sqlite3.connect(DB)

    df_base, skipped_base, n_days = run_variant(con, use_range_fallback=False)
    df_base.to_csv('ic_range_fallback_baseline.csv', index=False)
    summarize('BASELINE (gex-only, current live logic)', df_base, skipped_base, n_days)
    print()

    df_fb, skipped_fb, _ = run_variant(con, use_range_fallback=True)
    df_fb.to_csv('ic_range_fallback_variant.csv', index=False)
    summarize('WITH RANGE FALLBACK (11:10, no breakout of 9:30-11:00 range -> enter regardless of gex)',
               df_fb, skipped_fb, n_days)

    con.close()

    extra_days = set(df_fb.day) - set(df_base.day)
    print(f"\nExtra days traded only because of the range fallback: {len(extra_days)}")
    if extra_days:
        extra = df_fb[df_fb.day.isin(extra_days)]
        print(f"  those {len(extra)} extra days: win={(extra.pnl_dollar>0).mean()*100:.1f}% "
              f"sum$={extra.pnl_dollar.sum():+.0f} avg=${extra.pnl_dollar.mean():.1f} worst=${extra.pnl_dollar.min():.0f}")

    print('\nelapsed', time.time() - t0)
