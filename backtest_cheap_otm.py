"""
Same 3-bar momentum signal/entry timing and +50% exit target as
backtest_3bar_trend.py, but the strike selection is different: never buy ATM.
Instead, walk out of the money one strike at a time (same OTM-direction
convention as sweep_otm.py: higher strikes for a call, lower for a put) and
buy the FIRST strike whose entry print costs under $2.00 -- the closest-to-
money OTM contract that still clears the price ceiling, not the deepest one
that happens to be cheap.

If no strike within MAX_WALK of ATM prices under $2 at entry, that day is
skipped (no trade) rather than forced into an illiquid far-OTM print.
"""
import json
import sqlite3
from pathlib import Path

import pandas as pd

DB = Path.home() / "proj" / "option_history" / "qqq_spx_0dte_1m.sqlite"
NY = "America/New_York"
TARGET_MULT = 0.50
MAX_PRICE = 2.00
MAX_WALK = 40  # strikes to try outward before giving up on a day
MULT = 100  # $ per contract point

SYMBOLS = {
    "SPX": {"und_sym": "SPX", "opt_prefix": "O:SPXW"},
    "QQQ": {"und_sym": "QQQ", "opt_prefix": "O:QQQ"},
}


def load_underlying(con, und_sym):
    df = pd.read_sql(
        "select day, ts, o, h, l, c, v from und_1m where sym=? order by day, ts",
        con, params=(und_sym,),
    )
    df["t"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.tz_convert(NY)
    return df


SIGNAL_THRESHOLD = 0.10  # fraction of the 3-bar range bar 3 must clear the midpoint by


def get_signal_for_day(day_df):
    day_df = day_df.set_index("t")
    try:
        bar0 = day_df.at_time("10:00")
        bar1 = day_df.at_time("10:01")
        bar2 = day_df.at_time("10:02")
    except Exception:
        return None
    if len(bar0) != 1 or len(bar1) != 1 or len(bar2) != 1:
        return None
    hi = max(bar0["h"].iloc[0], bar1["h"].iloc[0], bar2["h"].iloc[0])
    lo = min(bar0["l"].iloc[0], bar1["l"].iloc[0], bar2["l"].iloc[0])
    rng = hi - lo
    if rng <= 0:
        return None
    mid = (hi + lo) / 2
    c2 = bar2["c"].iloc[0]
    if c2 > mid + SIGNAL_THRESHOLD * rng:
        return "call"
    elif c2 < mid - SIGNAL_THRESHOLD * rng:
        return "put"
    return None


def get_entry_spot(day_df):
    day_df = day_df.set_index("t")
    try:
        bar3 = day_df.at_time("10:03")
    except Exception:
        return None
    if len(bar3) != 1:
        return None
    return bar3["o"].iloc[0]


def parse_contract(contract, prefix):
    rest = contract[len(prefix):]
    right = rest[6]
    strike = int(rest[7:]) / 1000.0
    return right, strike


def strikes_for_day(con, day, prefix, right_letter):
    rows = pd.read_sql(
        "select distinct contract from opt_1m where day=? and contract like ?",
        con, params=(day, prefix + "%"),
    )
    if rows.empty:
        return None
    rows["right"], rows["strike"] = zip(*rows["contract"].map(lambda c: parse_contract(c, prefix)))
    rows = rows[rows["right"] == right_letter].sort_values("strike").reset_index(drop=True)
    if rows.empty:
        return None
    return rows


def fetch_ticks(con, day, contract, entry_ts_floor):
    ticks = pd.read_sql(
        "select ts, c from opt_1m where day=? and contract=? order by ts",
        con, params=(day, contract),
    )
    ticks = ticks.dropna(subset=["c"])
    ticks = ticks[ticks["ts"] >= entry_ts_floor]
    return ticks


def find_cheap_otm(con, day, strikes_df, right_letter, spot, entry_ts_floor):
    atm_idx = (strikes_df["strike"] - spot).abs().idxmin()
    n = len(strikes_df)
    for step in range(1, MAX_WALK + 1):
        idx = atm_idx + step if right_letter == "C" else atm_idx - step
        if idx < 0 or idx >= n:
            break
        row = strikes_df.iloc[idx]
        ticks = fetch_ticks(con, day, row["contract"], entry_ts_floor)
        if ticks.empty:
            continue
        entry_price = ticks.iloc[0]["c"]
        if entry_price <= 0:
            continue
        if entry_price < MAX_PRICE:
            return row["contract"], row["strike"], step, ticks
    return None


def simulate(ticks, target_mult):
    entry_price = ticks.iloc[0]["c"]
    target = entry_price * (1 + target_mult)
    after = ticks.iloc[1:]
    hit = after[after["c"] >= target]
    if not hit.empty:
        exit_price = hit.iloc[0]["c"]
        hit_target = True
    else:
        exit_price = ticks.iloc[-1]["c"]
        hit_target = False
    pnl_pct = (exit_price - entry_price) / entry_price
    pnl_dollar = (exit_price - entry_price) * MULT
    return {
        "entry_price": entry_price, "exit_price": exit_price,
        "pnl_pct": pnl_pct, "pnl_dollar": pnl_dollar, "hit_target": hit_target,
    }


def main():
    con = sqlite3.connect(DB)
    all_trades = []

    for label, cfg in SYMBOLS.items():
        und = load_underlying(con, cfg["und_sym"])
        n_days = 0
        n_skipped_no_signal = 0
        n_skipped_no_cheap_strike = 0
        for day, day_df in und.groupby("day"):
            signal = get_signal_for_day(day_df)
            if signal is None:
                continue
            n_days += 1
            spot = get_entry_spot(day_df)
            if spot is None:
                continue
            right_letter = "C" if signal == "call" else "P"
            strikes_df = strikes_for_day(con, day, cfg["opt_prefix"], right_letter)
            if strikes_df is None:
                continue
            entry_dt = day_df["t"].iloc[0].normalize() + pd.Timedelta(hours=10, minutes=3)
            entry_ts_floor = int(entry_dt.tz_convert("UTC").timestamp() * 1000)
            found = find_cheap_otm(con, day, strikes_df, right_letter, spot, entry_ts_floor)
            if found is None:
                n_skipped_no_cheap_strike += 1
                continue
            contract, strike, steps_otm, ticks = found
            r = simulate(ticks, TARGET_MULT)
            r.update({
                "day": day, "symbol": label, "signal": signal, "contract": contract,
                "strike": strike, "spot": spot, "steps_otm": steps_otm,
            })
            all_trades.append(r)
        print(f"{label}: {n_days} signal days, {n_skipped_no_cheap_strike} skipped (no strike <${MAX_PRICE} within {MAX_WALK} steps)")

    con.close()

    df = pd.DataFrame(all_trades)
    df.to_csv(Path(__file__).parent / "trades_cheap_otm.csv", index=False)

    def summary(d):
        n = len(d)
        wins = int((d["pnl_pct"] > 0).sum())
        return {
            "n": n,
            "win_rate": wins / n,
            "hit_rate": float(d["hit_target"].mean()),
            "avg_pnl": float(d["pnl_pct"].mean()),
            "median_pnl": float(d["pnl_pct"].median()),
            "worst_pnl": float(d["pnl_pct"].min()),
            "best_pnl": float(d["pnl_pct"].max()),
            "sum_pnl": float(d["pnl_pct"].sum()),
            "avg_pnl_dollar": float(d["pnl_dollar"].mean()),
            "median_pnl_dollar": float(d["pnl_dollar"].median()),
            "worst_pnl_dollar": float(d["pnl_dollar"].min()),
            "best_pnl_dollar": float(d["pnl_dollar"].max()),
            "sum_pnl_dollar": float(d["pnl_dollar"].sum()),
            "avg_entry_price": float(d["entry_price"].mean()),
            "avg_steps_otm": float(d["steps_otm"].mean()),
        }

    summaries = {}
    cum_series = {}
    for sym, d in df.groupby("symbol"):
        d = d.sort_values("day").reset_index(drop=True)
        summaries[sym] = summary(d)
        cum_pct = d["pnl_pct"].cumsum()
        cum_dollar = d["pnl_dollar"].cumsum()
        cum_series[sym] = [
            {"day": day, "cum": float(c), "cum_dollar": float(cd)}
            for day, c, cd in zip(d["day"], cum_pct, cum_dollar)
        ]
        print(f"\n{sym}: n={summaries[sym]['n']} win={summaries[sym]['win_rate']:.1%} "
              f"avg%={summaries[sym]['avg_pnl']:+.1%} sum%={summaries[sym]['sum_pnl']:+.1%} "
              f"sum$={summaries[sym]['sum_pnl_dollar']:+.0f} avg_steps_otm={summaries[sym]['avg_steps_otm']:.1f} "
              f"avg_cost=${summaries[sym]['avg_entry_price']:.2f}")

    trades_out = df[["day", "symbol", "signal", "contract", "strike", "spot", "steps_otm",
                      "entry_price", "exit_price", "pnl_pct", "pnl_dollar", "hit_target"]].copy()
    trades_out["pnl_pct"] = trades_out["pnl_pct"] * 100
    trades_out = trades_out.round({"spot": 2, "entry_price": 2, "exit_price": 2, "pnl_pct": 1, "pnl_dollar": 2})

    out = {
        "max_price": MAX_PRICE,
        "summaries": summaries,
        "cum_series": cum_series,
        "trades": trades_out.sort_values(["symbol", "day"], ascending=[True, False]).to_dict(orient="records"),
    }
    with open(Path(__file__).parent / "cheap_otm_data.json", "w") as f:
        json.dump(out, f)
    print("\nsaved cheap_otm_data.json")


if __name__ == "__main__":
    main()
