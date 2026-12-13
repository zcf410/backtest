"""
Rebuilds monthly_data.json and pf_breakdown.json from credit_spread_trades_all.csv
(the combined SPY+QQQ+SPX trade ledger rebuild_report_data.py also reads) --
these two feed the report's "P&L by month" and "Profit factor over time"
sections and were stale (pre-dating the width-cap / QQQ-history / deep_history
fixes in backtest.py), unlike report_data.json which was already refreshed.
"""
import json

import pandas as pd

SYMBOLS = ["SPY", "QQQ", "SPX"]

df = pd.read_csv("credit_spread_trades_all.csv", parse_dates=["entry_date", "exit_date"])
df["exit_month"] = df["exit_date"].dt.to_period("M").astype(str)
df["exit_year"] = df["exit_date"].dt.year.astype(str)

# ---------------- monthly_data.json ----------------
all_months = sorted(df["exit_month"].unique())
monthly_rows = []
for m in all_months:
    row = {"month": m}
    for sym in SYMBOLS:
        d = df[(df.symbol == sym) & (df.exit_month == m)]
        n = len(d)
        row[sym] = {
            "n": n, "wins": int((d.pnl_total > 0).sum()),
            "sum_pnl": float(d.pnl_total.sum()) if n else 0,
            "win_rate": float((d.pnl_total > 0).mean()) if n else 0,
        }
    monthly_rows.append(row)

json.dump({"months": all_months, "data": monthly_rows}, open("monthly_data.json", "w"))
print(f"wrote monthly_data.json ({len(all_months)} months)")


# ---------------- pf_breakdown.json ----------------
def pf_row(d, key, key_val):
    n = len(d)
    wins = d[d.pnl_total > 0]
    losses = d[d.pnl_total <= 0]
    n_win, n_loss = len(wins), len(losses)
    sum_pnl = float(d.pnl_total.sum())
    if n == 0:
        kind, pf = "empty", None
    elif n_loss == 0:
        kind, pf = "all_wins", None
    elif n_win == 0:
        kind, pf = "all_losses", None
    else:
        kind = "normal"
        pf = float(wins.pnl_total.sum() / abs(losses.pnl_total.sum()))
    return {key: key_val, "n": n, "pf": pf, "kind": kind, "n_win": n_win, "n_loss": n_loss, "sum_pnl": sum_pnl}


yearly, monthly = {}, {}
for sym in SYMBOLS:
    dsym = df[df.symbol == sym]
    yearly[sym] = [pf_row(dsym[dsym.exit_year == y], "year", y) for y in sorted(dsym.exit_year.unique())]
    monthly[sym] = [pf_row(dsym[dsym.exit_month == m], "month", m) for m in sorted(dsym.exit_month.unique())]

json.dump({"yearly": yearly, "monthly": monthly}, open("pf_breakdown.json", "w"))
print("wrote pf_breakdown.json")
