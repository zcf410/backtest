"""
Rebuilds variant_compare.json (baseline + the 3 exit-rule variants from
run_variants.py's trades_seqvariant_*.csv) -- run run_variants.py first to
refresh those CSVs with the current backtest.py before running this.
"""
import json
from pathlib import Path

import pandas as pd

HERE = Path(__file__).parent
SYMBOLS = ["SPY", "QQQ"]


def stats_for(d):
    n = len(d)
    wins = d[d.pnl_total > 0]
    losses = d[d.pnl_total <= 0]
    loss_sum = losses.pnl_total.sum()
    pf = wins.pnl_total.sum() / abs(loss_sum) if loss_sum != 0 else float("inf")
    return {
        "n": n, "win_rate": len(wins) / n if n else 0.0, "profit_factor": pf,
        "sum_pnl": float(d.pnl_total.sum()), "avg_hold": float(d.dte_held.mean()) if n else 0.0,
    }


baseline_df = pd.read_csv(HERE / "credit_spread_trades.csv")

variants = {"baseline": baseline_df}
for vname in ["profit_only", "time_only", "hold_to_exp"]:
    variants[vname] = pd.read_csv(HERE / f"trades_seqvariant_{vname}.csv")

out = {}
for vname, df in variants.items():
    out[vname] = {sym: stats_for(df[df.symbol == sym]) for sym in SYMBOLS}

json.dump(out, open(HERE / "variant_compare.json", "w"))
print("wrote variant_compare.json")
for vname, syms in out.items():
    for sym, s in syms.items():
        print(f"  {vname}/{sym}: n={s['n']} pf={s['profit_factor']:.2f} sum_pnl=${s['sum_pnl']:.0f}")
