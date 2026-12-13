"""
How much does spread width matter for profit factor?

SPY/QQQ pick width as WIDTH_PCT_OF_SPOT (currently 1%) of spot, rounded to the
nearest $1 -- sweeping that pct directly (rather than a fixed dollar width)
keeps it comparable across the whole multi-year window, since spot moved from
~$290 to ~$740 over the backtest period. SPX already uses a fixed point width
(20) instead of the pct rule, so it's swept as a fixed width directly.

Reuses backtest.py's run_symbol unchanged -- just overrides the module-level
WIDTH_PCT_OF_SPOT global before each SPY/QQQ call (run_symbol reads it fresh
every call, not at import time, so this works cleanly) and passes fixed_width
straight through for SPX.
"""
import datetime as dt
import json
from pathlib import Path

import pandas as pd

import backtest
from owl_client import get_bars
from backtest import bars_to_df, build_daily_signals, run_symbol, deep_history

HERE = Path(__file__).parent

WIDTH_PCTS = [0.005, 0.0075, 0.01, 0.0125, 0.015, 0.02, 0.03]  # SPY/QQQ, 1% = current default
SPX_WIDTHS = [10, 15, 20, 25, 30, 40]  # points, 20 = current default


def pf_stats(tdf):
    n = len(tdf)
    if n == 0:
        return dict(n=0, win_rate=None, profit_factor=None, sum_pnl=0, avg_contracts=0)
    wins = tdf[tdf.pnl_total > 0]
    losses = tdf[tdf.pnl_total <= 0]
    loss_sum = losses.pnl_total.sum()
    pf = wins.pnl_total.sum() / abs(loss_sum) if loss_sum != 0 else float("inf")
    return dict(
        n=n, win_rate=len(wins) / n, profit_factor=pf,
        sum_pnl=float(tdf.pnl_total.sum()), avg_contracts=float(tdf.contracts.mean()),
    )


def main():
    today = dt.date.today()
    print("fetching SPY/QQQ/SPX + VIX history...")
    spy_bars = deep_history("SPY", dt.date(2019, 1, 1), today) + get_bars("SPY", period="1d", limit=5000)["bars"]
    vix_bars = deep_history("VIX", dt.date(2019, 1, 1), today) + get_bars("VIX", period="1d", limit=5000)["bars"]
    # bare limit=5000 calls silently truncate QQQ/SPX history (confirmed live 2026-11-23,
    # same fix already applied to backtest.py's main() / run_spx.py) -- deep_history's
    # chunked from/to is what actually returns dense, current-to-2019 history.
    qqq_bars = deep_history("QQQ", dt.date(2019, 1, 1), today) + get_bars("QQQ", period="1d", limit=5000)["bars"]
    spx_bars = deep_history("SPX", dt.date(2019, 1, 1), today) + get_bars("SPX", period="1d", limit=5000)["bars"]
    spy_df, qqq_df, spx_df = bars_to_df(spy_bars), bars_to_df(qqq_bars), bars_to_df(spx_bars)
    vix_df = bars_to_df(vix_bars)

    spy_sig = build_daily_signals(spy_df, vix_df)
    qqq_sig = build_daily_signals(qqq_df, vix_df)
    spx_sig = build_daily_signals(spx_df, vix_df)
    print(f"SPY {spy_sig.index[0]}..{spy_sig.index[-1]} ({len(spy_sig)}d)  "
          f"QQQ {qqq_sig.index[0]}..{qqq_sig.index[-1]} ({len(qqq_sig)}d)  "
          f"SPX {spx_sig.index[0]}..{spx_sig.index[-1]} ({len(spx_sig)}d)")

    results = {"SPY": [], "QQQ": [], "SPX": []}

    orig_pct = backtest.WIDTH_PCT_OF_SPOT
    try:
        for pct in WIDTH_PCTS:
            backtest.WIDTH_PCT_OF_SPOT = pct
            for label, root, und_df, sig_df in [("SPY", "SPY", spy_df, spy_sig), ("QQQ", "QQQ", qqq_df, qqq_sig)]:
                tdf, _ = run_symbol(label, root, und_df, sig_df)
                stats = pf_stats(tdf)
                stats["width_param"] = pct
                results[label].append(stats)
                print(f"  {label} width_pct={pct*100:.2f}%: n={stats['n']} "
                      f"pf={stats['profit_factor']:.2f} sum_pnl=${stats['sum_pnl']:.0f}" if stats['n'] else
                      f"  {label} width_pct={pct*100:.2f}%: no trades")
    finally:
        backtest.WIDTH_PCT_OF_SPOT = orig_pct

    for w in SPX_WIDTHS:
        tdf, _ = run_symbol("SPX", "SPXW", spx_df, spx_sig, fixed_width=w)
        stats = pf_stats(tdf)
        stats["width_param"] = w
        results["SPX"].append(stats)
        print(f"  SPX width={w}pt: n={stats['n']} "
              f"pf={stats['profit_factor']:.2f} sum_pnl=${stats['sum_pnl']:.0f}" if stats['n'] else
              f"  SPX width={w}pt: no trades")

    (HERE / "width_sweep.json").write_text(json.dumps(results, indent=2, default=str))
    print(f"\nsaved width_sweep.json")


if __name__ == "__main__":
    main()
