"""
Same strategy, SPX instead of SPY/QQQ -- underlying ticker 'SPX', options root
'SPXW' (PM-settled weeklies, same convention note from the API docs: SPXW is
what nearly every 0DTE/intraday-style system actually trades). Spread width
fixed at 20 points instead of the 1%-of-spot rule used for SPY/QQQ.
"""
import datetime as dt
from pathlib import Path

import pandas as pd

from owl_client import get_bars
from backtest import bars_to_df, build_daily_signals, deep_history, run_symbol

HERE = Path(__file__).parent
FIXED_WIDTH = 20


def main():
    print("fetching SPX + VIX...")
    # A plain limit=5000 call (no from_/to) silently truncates on this OWL endpoint --
    # confirmed live 2026-11-23 it returned bars ending 2026-10-30, three-plus weeks
    # stale, starting only from 2023-02-14. deep_history's chunked from_/to (same fix
    # already applied to backtest.py's main() for SPY/VIX) is what actually returns
    # dense, current history.
    today = dt.date.today()
    spx_bars = deep_history("SPX", dt.date(2019, 1, 1), today) + get_bars("SPX", period="1d", limit=5000)["bars"]
    vix_bars = deep_history("VIX", dt.date(2019, 1, 1), today) + get_bars("VIX", period="1d", limit=5000)["bars"]
    spx_df, vix_df = bars_to_df(spx_bars), bars_to_df(vix_bars)
    print(f"SPX {spx_df.index[0]}..{spx_df.index[-1]} ({len(spx_df)})")
    print(f"VIX {vix_df.index[0]}..{vix_df.index[-1]} ({len(vix_df)})")

    spx_sig = build_daily_signals(spx_df, vix_df)
    print(f"SPX signal window: {spx_sig.index[0]}..{spx_sig.index[-1]} ({len(spx_sig)} days)")

    tdf, skipped = run_symbol("SPX", "SPXW", spx_df, spx_sig, fixed_width=FIXED_WIDTH)
    print(f"\nSPX: {len(tdf)} trades, {skipped} days skipped on IVP<30")
    tdf.to_csv(HERE / "trades_spx.csv", index=False)

    n = len(tdf)
    wins = tdf[tdf.pnl_total > 0]
    losses = tdf[tdf.pnl_total <= 0]
    pf = wins.pnl_total.sum() / abs(losses.pnl_total.sum()) if len(losses) and losses.pnl_total.sum() != 0 else float("inf")
    print(f"SPX: n={n} win={len(wins)/n:.1%} pf={pf:.2f} sum_pnl=${tdf.pnl_total.sum():.0f} "
          f"avg_hold={tdf.dte_held.mean():.0f}d avg_contracts={tdf.contracts.mean():.1f} "
          f"worst=${tdf.pnl_total.min():.0f} best=${tdf.pnl_total.max():.0f}")
    print(tdf['exit_reason'].value_counts())


if __name__ == "__main__":
    main()
