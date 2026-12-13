"""
The strategy's monthly P&L is positively correlated with its own underlying's
monthly return (market_corr.py: +0.18 to +0.38) -- it already does worse when
the market falls. This tests the most direct, actionable filter for that: only
enter when spot is above its own trailing N-day SMA (a basic trend filter),
skipping entries that start out already in a downtrend.

Uses backtest.py's run_symbol unchanged via its new optional
require_uptrend_sma kwarg (None = no filter, matching current default
behavior exactly) at the current default widths (1% of spot for SPY/QQQ,
20pt for SPX).
"""
import datetime as dt
import json
from pathlib import Path

import pandas as pd

from owl_client import get_bars
from backtest import bars_to_df, build_daily_signals, run_symbol, deep_history

HERE = Path(__file__).parent

SMA_WINDOWS = [20, 50, 100, 200]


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

    symbols = [
        ("SPY", "SPY", spy_df, spy_sig, None), ("QQQ", "QQQ", qqq_df, qqq_sig, None),
        ("SPX", "SPXW", spx_df, spx_sig, 20),
    ]

    results = {"SPY": [], "QQQ": [], "SPX": []}

    for label, root, und_df, sig_df, fw in symbols:
        tdf, _ = run_symbol(label, root, und_df, sig_df, fixed_width=fw)
        stats = pf_stats(tdf)
        stats["sma"] = None
        results[label].append(stats)
        print(f"  {label} baseline (no trend filter): n={stats['n']} pf={stats['profit_factor']:.2f} "
              f"sum_pnl=${stats['sum_pnl']:.0f}")

    for sma in SMA_WINDOWS:
        for label, root, und_df, sig_df, fw in symbols:
            tdf, _ = run_symbol(label, root, und_df, sig_df, fixed_width=fw, require_uptrend_sma=sma)
            stats = pf_stats(tdf)
            stats["sma"] = sma
            results[label].append(stats)
            if stats["n"]:
                print(f"  {label} sma={sma}d: n={stats['n']} pf={stats['profit_factor']:.2f} "
                      f"sum_pnl=${stats['sum_pnl']:.0f}")
            else:
                print(f"  {label} sma={sma}d: no trades")

    (HERE / "trend_filter_sweep.json").write_text(json.dumps(results, indent=2, default=str))
    print("\nsaved trend_filter_sweep.json")


if __name__ == "__main__":
    main()
