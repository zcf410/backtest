"""
True sequential re-backtest of each exit-rule variant -- NOT the same fixed
106 entries as the baseline. Since this strategy only opens a new position
when flat, a different exit rule changes how long positions stay open, which
changes which days are even eligible for a new entry. So each variant here
re-runs the full entry scanner from scratch with that variant's exit rule.
"""
import datetime as dt
import json
from pathlib import Path

import pandas as pd

from owl_client import get_bars
from backtest import (
    bars_to_df, deep_history, build_daily_signals, run_symbol,
)

HERE = Path(__file__).parent

VARIANTS = {
    "profit_only": dict(use_profit_target=True, use_time_stop=False),
    "time_only": dict(use_profit_target=False, use_time_stop=True),
    "hold_to_exp": dict(use_profit_target=False, use_time_stop=False),
}


def main():
    print("loading underlying + VIX history (cached)...")
    today = dt.date.today()
    spy_bars = deep_history("SPY", dt.date(2019, 1, 1), today) + get_bars("SPY", period="1d", limit=5000)["bars"]
    vix_bars = deep_history("VIX", dt.date(2019, 1, 1), today) + get_bars("VIX", period="1d", limit=5000)["bars"]
    # bare limit=5000 silently truncates QQQ history (confirmed live 2026-11-23, same fix
    # already applied to backtest.py's main()) -- deep_history's chunked from/to is what
    # actually returns dense, current-to-2019 history.
    qqq_bars = deep_history("QQQ", dt.date(2019, 1, 1), today) + get_bars("QQQ", period="1d", limit=5000)["bars"]
    spy_df, qqq_df, vix_df = bars_to_df(spy_bars), bars_to_df(qqq_bars), bars_to_df(vix_bars)

    spy_sig = build_daily_signals(spy_df, vix_df)
    qqq_sig = build_daily_signals(qqq_df, vix_df)

    for vname, flags in VARIANTS.items():
        print(f"\n=== variant: {vname} ({flags}) ===")
        rows = []
        for label, root, sig_df in [("SPY", "SPY", spy_sig), ("QQQ", "QQQ", qqq_sig)]:
            tdf, skipped = run_symbol(label, root, None, sig_df, **flags)
            print(f"  {label}: {len(tdf)} trades")
            rows.append(tdf)
        allt = pd.concat(rows, ignore_index=True)
        allt.to_csv(HERE / f"trades_seqvariant_{vname}.csv", index=False)

        for sym, d in allt.groupby("symbol"):
            n = len(d)
            wins = (d.pnl_total > 0).sum()
            win_sum = d[d.pnl_total > 0].pnl_total.sum()
            loss_sum = d[d.pnl_total <= 0].pnl_total.sum()
            pf = win_sum / abs(loss_sum) if loss_sum != 0 else float("inf")
            print(f"  {sym}: n={n} win={wins/n:.1%} pf={pf:.2f} sum_pnl=${d.pnl_total.sum():.0f} "
                  f"avg_hold={d.dte_held.mean():.0f}d worst=${d.pnl_total.min():.0f} best=${d.pnl_total.max():.0f}")


if __name__ == "__main__":
    main()
