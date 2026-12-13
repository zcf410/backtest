"""
Re-simulates the same 106 entries from credit_spread_trades.csv against three
alternate exit rules, reusing the already-cached full-leg price series (every
trade's legs were originally fetched entry->expiry regardless of where the
original 50%/21-DTE exit landed, so this needs zero new API calls).

Variants:
  A "profit_only"  -- 50% profit target, no 21 DTE time stop (ride to expiry if never hit)
  B "time_only"    -- 21 DTE time stop, no profit target (always hold the full 24 days)
  C "hold_to_exp"  -- neither -- hold every trade to expiration
"""
import datetime as dt
import json
from pathlib import Path

import pandas as pd

from owl_client import get_bars
from backtest import bars_to_df, deep_history, MULT, TIME_STOP_DTE, PROFIT_TARGET_PCT

HERE = Path(__file__).parent


def fetch_leg_series(symbol, start, end):
    bars = deep_history(symbol, start, end + dt.timedelta(days=2), chunk_days=20)
    return bars_to_df(bars)


def occ_symbol_from_strike(root, expiry, right, strike):
    yy = expiry.strftime("%y%m%d")
    strike_i = int(round(strike * 1000))
    return f"O:{root}{yy}{right}{strike_i:08d}"


def simulate_variant(combined, entry_credit, expiry, time_stop_date, use_profit_target, use_time_stop):
    for dd, r2 in combined.iterrows():
        cur_value = r2["short_c"] - r2["long_c"]
        if use_profit_target and cur_value <= entry_credit * (1 - PROFIT_TARGET_PCT):
            return dd, cur_value, "profit_target"
        if use_time_stop and dd >= time_stop_date:
            return dd, cur_value, "time_stop"
    if combined.empty:
        return None, None, None
    return combined.index[-1], combined.iloc[-1]["short_c"] - combined.iloc[-1]["long_c"], (
        "expiry" if not use_time_stop and not use_profit_target else "data_end"
    )


def main():
    base = pd.read_csv(HERE / "credit_spread_trades.csv")
    variants = {
        "profit_only": dict(use_profit_target=True, use_time_stop=False),
        "time_only": dict(use_profit_target=False, use_time_stop=True),
        "hold_to_exp": dict(use_profit_target=False, use_time_stop=False),
    }

    all_rows = {k: [] for k in variants}

    for i, row in base.iterrows():
        root = row["symbol"]
        d = dt.date.fromisoformat(row["entry_date"])
        expiry = dt.date.fromisoformat(row["expiry"])
        short_sym = occ_symbol_from_strike(root, expiry, "P", row["short_strike"])
        long_sym = occ_symbol_from_strike(root, expiry, "P", row["long_strike"])

        short_full = fetch_leg_series(short_sym, d, expiry)
        long_full = fetch_leg_series(long_sym, d, expiry)
        if short_full.empty or long_full.empty:
            continue
        combined = short_full[["c"]].rename(columns={"c": "short_c"}).join(
            long_full[["c"]].rename(columns={"c": "long_c"}), how="inner"
        )
        combined = combined[(combined.index > d) & (combined.index <= expiry)]
        combined = combined[combined["short_c"] >= combined["long_c"]]
        if combined.empty:
            continue

        time_stop_date = expiry - dt.timedelta(days=TIME_STOP_DTE)
        entry_credit = row["entry_credit"]
        contracts = row["contracts"]

        for vname, cfg in variants.items():
            exit_date, exit_credit, exit_reason = simulate_variant(
                combined, entry_credit, expiry, time_stop_date, **cfg
            )
            if exit_date is None:
                continue
            pnl_per_contract = (entry_credit - exit_credit) * MULT
            pnl_total = pnl_per_contract * contracts
            all_rows[vname].append({
                "symbol": root, "entry_date": row["entry_date"], "exit_date": str(exit_date),
                "expiry": row["expiry"], "ivp": row["ivp"], "entry_credit": entry_credit,
                "exit_credit": exit_credit, "contracts": contracts,
                "pnl_total": pnl_total, "exit_reason": exit_reason,
                "dte_held": (exit_date - d).days,
            })
        if i % 20 == 0:
            print(f"  ...{i}/{len(base)} trades resimulated")

    for vname, rows in all_rows.items():
        df = pd.DataFrame(rows)
        df.to_csv(HERE / f"trades_variant_{vname}.csv", index=False)
        print(f"\n=== {vname} ({len(df)} trades) ===")
        for sym, d in df.groupby("symbol"):
            n = len(d)
            wins = (d.pnl_total > 0).sum()
            win_sum = d[d.pnl_total > 0].pnl_total.sum()
            loss_sum = d[d.pnl_total <= 0].pnl_total.sum()
            pf = win_sum / abs(loss_sum) if loss_sum != 0 else float("inf")
            print(f"  {sym}: n={n} win={wins/n:.1%} pf={pf:.2f} sum_pnl=${d.pnl_total.sum():.0f} "
                  f"avg_hold={d.dte_held.mean():.0f}d worst=${d.pnl_total.min():.0f} best=${d.pnl_total.max():.0f}")


if __name__ == "__main__":
    main()
