"""
Correlation between the strategy's monthly P&L (per symbol, from monthly_data.json)
and that same symbol's own monthly market return -- plus VIX's monthly change, since
the strategy is explicitly a vol-selling strategy (IVP/VRP gated) and a vol-regime
correlation is at least as relevant as a pure directional one.
"""
import datetime as dt
import json
from pathlib import Path

import numpy as np
import pandas as pd

from owl_client import get_bars
from backtest import bars_to_df, deep_history

HERE = Path(__file__).parent


def monthly_market_returns(df):
    """df indexed by date with a 'c' close column -> Series indexed by 'YYYY-MM' of
    that month's simple return (last close this month / last close prior month - 1)."""
    s = df["c"].copy()
    s.index = pd.to_datetime(s.index)
    monthly_last = s.resample("ME").last()
    ret = monthly_last.pct_change() * 100
    ret.index = ret.index.strftime("%Y-%m")
    return ret


def main():
    today = dt.date.today()
    print("fetching underlying + VIX history...")
    spy_bars = deep_history("SPY", dt.date(2019, 1, 1), today) + get_bars("SPY", period="1d", limit=5000)["bars"]
    vix_bars = deep_history("VIX", dt.date(2019, 1, 1), today) + get_bars("VIX", period="1d", limit=5000)["bars"]
    # bare limit=5000 calls silently truncate QQQ/SPX history (confirmed live 2026-11-23,
    # same fix already applied to backtest.py's main() / run_spx.py) -- deep_history's
    # chunked from/to is what actually returns dense, current-to-2019 history.
    qqq_bars = deep_history("QQQ", dt.date(2019, 1, 1), today) + get_bars("QQQ", period="1d", limit=5000)["bars"]
    spx_bars = deep_history("SPX", dt.date(2019, 1, 1), today) + get_bars("SPX", period="1d", limit=5000)["bars"]
    spy_df, qqq_df, spx_df = bars_to_df(spy_bars), bars_to_df(qqq_bars), bars_to_df(spx_bars)
    vix_df = bars_to_df(vix_bars)

    mkt_ret = {"SPY": monthly_market_returns(spy_df), "QQQ": monthly_market_returns(qqq_df),
               "SPX": monthly_market_returns(spx_df)}
    vix_chg = monthly_market_returns(vix_df)  # VIX's own monthly % change

    monthly = json.load(open(HERE / "monthly_data.json"))["data"]

    results = {}
    for sym in ["SPY", "QQQ", "SPX"]:
        rows = []
        for m in monthly:
            month = m["month"]
            pnl = m[sym]["sum_pnl"]
            if month in mkt_ret[sym].index and month in vix_chg.index:
                rows.append({"month": month, "strategy_pnl": pnl,
                             "mkt_ret_pct": mkt_ret[sym][month], "vix_chg_pct": vix_chg[month]})
        dfm = pd.DataFrame(rows).dropna()

        corr_mkt = dfm["strategy_pnl"].corr(dfm["mkt_ret_pct"])
        corr_mkt_abs = dfm["strategy_pnl"].corr(dfm["mkt_ret_pct"].abs())
        corr_vix = dfm["strategy_pnl"].corr(dfm["vix_chg_pct"])

        # down-market months only (market return < 0) -- does the strategy still make money?
        down = dfm[dfm["mkt_ret_pct"] < 0]
        down_win_rate = (down["strategy_pnl"] > 0).mean() if len(down) else None
        down_avg_pnl = down["strategy_pnl"].mean() if len(down) else None

        print(f"\n=== {sym} ({len(dfm)} months with both strategy + market data) ===")
        print(f"  corr(strategy monthly $, market monthly %ret)      = {corr_mkt:+.3f}")
        print(f"  corr(strategy monthly $, |market monthly %ret|)    = {corr_mkt_abs:+.3f}")
        print(f"  corr(strategy monthly $, VIX monthly %chg)         = {corr_vix:+.3f}")
        print(f"  down-market months (mkt_ret<0): n={len(down)}, strategy win rate={down_win_rate:.1%}, "
              f"avg strategy $={down_avg_pnl:.0f}" if len(down) else "  no down-market months in sample")

        results[sym] = {
            "n_months": len(dfm), "corr_market_return": corr_mkt, "corr_abs_market_return": corr_mkt_abs,
            "corr_vix_change": corr_vix, "down_months_n": len(down), "down_months_win_rate": down_win_rate,
            "down_months_avg_pnl": down_avg_pnl,
        }

    (HERE / "market_corr.json").write_text(json.dumps(results, indent=2, default=str))
    print("\nsaved market_corr.json")


if __name__ == "__main__":
    main()
