"""
Same 3-bar momentum signal/entry as backtest_3bar_trend.py, but sweeps the exit
profit target instead of fixing it at +50%. Ticks are fetched once per trade
and replayed against every target multiplier in memory, so this only hits the
DB once per (day, contract) regardless of how many targets are tested.
"""
import json
import sqlite3
from pathlib import Path

import pandas as pd

DB = Path.home() / "proj" / "option_history" / "qqq_spx_0dte_1m.sqlite"
NY = "America/New_York"

SYMBOLS = {
    "SPX": {"und_sym": "SPX", "opt_prefix": "O:SPXW"},
    "QQQ": {"und_sym": "QQQ", "opt_prefix": "O:QQQ"},
}

# profit targets to test, as fraction of cost (0.25 = exit at +25%)
TARGETS = [0.10, 0.20, 0.30, 0.40, 0.50, 0.75, 1.00, 1.50, 2.00, 3.00]
NO_TARGET = None  # "let it ride to EOD" baseline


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


def pick_atm_contract(con, day, prefix, right_letter, spot):
    rows = pd.read_sql(
        "select distinct contract from opt_1m where day=? and contract like ?",
        con, params=(day, prefix + "%"),
    )
    if rows.empty:
        return None
    rows["right"], rows["strike"] = zip(*rows["contract"].map(lambda c: parse_contract(c, prefix)))
    rows = rows[rows["right"] == right_letter]
    if rows.empty:
        return None
    rows["dist"] = (rows["strike"] - spot).abs()
    rows = rows.sort_values("dist")
    return rows.iloc[0]["contract"]


def build_candidates(con, label, cfg):
    """One row per day a signal fired: day, signal, contract, spot, entry_ts_floor."""
    und = load_underlying(con, cfg["und_sym"])
    candidates = []
    for day, day_df in und.groupby("day"):
        signal = get_signal_for_day(day_df)
        if signal is None:
            continue
        spot = get_entry_spot(day_df)
        if spot is None:
            continue
        right_letter = "C" if signal == "call" else "P"
        contract = pick_atm_contract(con, day, cfg["opt_prefix"], right_letter, spot)
        if contract is None:
            continue
        entry_dt = day_df["t"].iloc[0].normalize() + pd.Timedelta(hours=10, minutes=3)
        entry_ts_floor = int(entry_dt.tz_convert("UTC").timestamp() * 1000)
        candidates.append({
            "day": day, "signal": signal, "contract": contract,
            "spot": spot, "entry_ts_floor": entry_ts_floor,
        })
    return candidates


def fetch_ticks(con, day, contract, entry_ts_floor):
    ticks = pd.read_sql(
        "select ts, c from opt_1m where day=? and contract=? order by ts",
        con, params=(day, contract),
    )
    ticks = ticks.dropna(subset=["c"])
    ticks = ticks[ticks["ts"] >= entry_ts_floor]
    return ticks


def simulate(ticks, target_mult):
    """target_mult=None means hold to the last print of the day (no target)."""
    if ticks.empty:
        return None
    entry_price = ticks.iloc[0]["c"]
    if entry_price <= 0:
        return None
    if target_mult is not None:
        target = entry_price * (1 + target_mult)
        after = ticks.iloc[1:]
        hit = after[after["c"] >= target]
        if not hit.empty:
            exit_price = hit.iloc[0]["c"]
            hit_target = True
        else:
            exit_price = ticks.iloc[-1]["c"]
            hit_target = False
    else:
        exit_price = ticks.iloc[-1]["c"]
        hit_target = False
    pnl_pct = (exit_price - entry_price) / entry_price
    pnl_dollar = (exit_price - entry_price) * 100
    return {"pnl_pct": pnl_pct, "pnl_dollar": pnl_dollar, "hit_target": hit_target}


def summarize(records):
    df = pd.DataFrame(records)
    n = len(df)
    if n == 0:
        return None
    wins = int((df["pnl_pct"] > 0).sum())
    return {
        "n": n,
        "win_rate": wins / n,
        "hit_rate": float(df["hit_target"].mean()),
        "avg_pnl": float(df["pnl_pct"].mean()),
        "median_pnl": float(df["pnl_pct"].median()),
        "worst_pnl": float(df["pnl_pct"].min()),
        "best_pnl": float(df["pnl_pct"].max()),
        "sum_pnl_dollar": float(df["pnl_dollar"].sum()),
        "sum_pnl": float(df["pnl_pct"].sum()),
    }


def main():
    con = sqlite3.connect(DB)
    all_targets = TARGETS + [NO_TARGET]
    results = {}  # symbol -> target_label -> summary

    for label, cfg in SYMBOLS.items():
        print(f"building candidates for {label}...")
        candidates = build_candidates(con, label, cfg)
        print(f"  {len(candidates)} signal days")

        # fetch ticks once per candidate
        tick_cache = []
        for c in candidates:
            ticks = fetch_ticks(con, c["day"], c["contract"], c["entry_ts_floor"])
            tick_cache.append(ticks)

        results[label] = {}
        for target in all_targets:
            key = "no_target" if target is None else f"{int(target*100)}"
            records = []
            for ticks in tick_cache:
                r = simulate(ticks, target)
                if r is not None:
                    records.append(r)
            s = summarize(records)
            results[label][key] = s
            tlabel = "EOD (no target)" if target is None else f"+{int(target*100)}%"
            print(f"  target {tlabel:>16}: n={s['n']:3d}  win={s['win_rate']:.1%}  "
                  f"avg={s['avg_pnl']:+.1%}  sum={s['sum_pnl']:+.1%}")

    con.close()

    out = {
        "targets": [f"{int(t*100)}" for t in TARGETS] + ["no_target"],
        "target_labels": [f"+{int(t*100)}%" for t in TARGETS] + ["EOD (no target)"],
        "results": results,
    }
    with open(Path(__file__).parent / "sweep_data.json", "w") as f:
        json.dump(out, f)
    print("\nsaved sweep_data.json")


if __name__ == "__main__":
    main()
