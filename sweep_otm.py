"""
Same 3-bar momentum signal/entry timing as backtest_3bar_trend.py, but sweeps
how far out-of-the-money the entered strike is, instead of always buying ATM.
Profit target held fixed at the original +50% baseline so only the strike
choice varies.

OTM distance is measured in *strikes*, not dollars/points -- we sort that
day's actually-traded strikes for the given right, find the one closest to
spot (ATM, offset 0), then walk N strikes further out of the money:
  - call: N strikes *above* spot (higher strikes = more OTM for a call)
  - put:  N strikes *below* spot (lower strikes = more OTM for a put)
Walking in strikes rather than a fixed $ amount keeps the comparison
meaningful across SPX (point strikes) and QQQ (dollar strikes) despite their
very different price levels and strike increments.
"""
import json
import sqlite3
from pathlib import Path

import pandas as pd

DB = Path.home() / "proj" / "option_history" / "qqq_spx_0dte_1m.sqlite"
NY = "America/New_York"
TARGET_MULT = 0.50  # fixed at the +50% baseline

SYMBOLS = {
    "SPX": {"und_sym": "SPX", "opt_prefix": "O:SPXW"},
    "QQQ": {"und_sym": "QQQ", "opt_prefix": "O:QQQ"},
}

OTM_STEPS = [0, 1, 2, 3, 5, 8, 12]  # 0 = ATM baseline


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
    return rows  # columns: contract, right, strike -- sorted ascending by strike


def pick_otm_contract(strikes_df, right_letter, spot, n_otm):
    atm_idx = (strikes_df["strike"] - spot).abs().idxmin()
    if right_letter == "C":
        idx = min(atm_idx + n_otm, len(strikes_df) - 1)
    else:
        idx = max(atm_idx - n_otm, 0)
    row = strikes_df.iloc[idx]
    return row["contract"], row["strike"]


def fetch_ticks(con, day, contract, entry_ts_floor):
    ticks = pd.read_sql(
        "select ts, c from opt_1m where day=? and contract=? order by ts",
        con, params=(day, contract),
    )
    ticks = ticks.dropna(subset=["c"])
    ticks = ticks[ticks["ts"] >= entry_ts_floor]
    return ticks


def simulate(ticks, target_mult):
    if ticks.empty:
        return None
    entry_price = ticks.iloc[0]["c"]
    if entry_price <= 0:
        return None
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
    return {"pnl_pct": pnl_pct, "hit_target": hit_target, "entry_price": entry_price}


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
        "sum_pnl": float(df["pnl_pct"].sum()),
        "avg_entry_price": float(df["entry_price"].mean()),
        "avg_strike_dist_pct": float(df["strike_dist_pct"].mean()),
    }


def main():
    con = sqlite3.connect(DB)
    results = {}

    for label, cfg in SYMBOLS.items():
        print(f"\n{label}:")
        und = load_underlying(con, cfg["und_sym"])

        # build (day, signal, spot, strikes_df) candidates
        candidates = []
        for day, day_df in und.groupby("day"):
            signal = get_signal_for_day(day_df)
            if signal is None:
                continue
            spot = get_entry_spot(day_df)
            if spot is None:
                continue
            right_letter = "C" if signal == "call" else "P"
            strikes_df = strikes_for_day(con, day, cfg["opt_prefix"], right_letter)
            if strikes_df is None:
                continue
            entry_dt = day_df["t"].iloc[0].normalize() + pd.Timedelta(hours=10, minutes=3)
            entry_ts_floor = int(entry_dt.tz_convert("UTC").timestamp() * 1000)
            candidates.append({
                "day": day, "signal": signal, "right": right_letter, "spot": spot,
                "strikes_df": strikes_df, "entry_ts_floor": entry_ts_floor,
            })
        print(f"  {len(candidates)} signal days")

        results[label] = {}
        for n_otm in OTM_STEPS:
            records = []
            for c in candidates:
                contract, strike = pick_otm_contract(c["strikes_df"], c["right"], c["spot"], n_otm)
                ticks = fetch_ticks(con, c["day"], contract, c["entry_ts_floor"])
                r = simulate(ticks, TARGET_MULT)
                if r is not None:
                    r["strike_dist_pct"] = abs(strike - c["spot"]) / c["spot"] * 100
                    records.append(r)
            s = summarize(records)
            results[label][str(n_otm)] = s
            print(f"  OTM+{n_otm:2d} strikes: n={s['n']:3d}  win={s['win_rate']:.1%}  "
                  f"avg={s['avg_pnl']:+.1%}  sum={s['sum_pnl']:+.1%}  "
                  f"avg_dist={s['avg_strike_dist_pct']:.2f}%  avg_cost=${s['avg_entry_price']:.2f}")

    con.close()

    out = {"otm_steps": [str(n) for n in OTM_STEPS], "results": results}
    with open(Path(__file__).parent / "otm_data.json", "w") as f:
        json.dump(out, f)
    print("\nsaved otm_data.json")


if __name__ == "__main__":
    main()
