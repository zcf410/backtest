"""
0DTE 3-bar momentum backtest: SPX (SPXW) and QQQ, run separately.

Signal (per day, per symbol):
  - Look at the underlying's 3 one-minute bars starting at 10:00, 10:01, 10:02 ET.
  - midpoint = (highest high + lowest low across the 3 bars) / 2; range = highest high - lowest low.
  - If bar 3's close is more than 10% of that range above the midpoint: uptrend -> buy ATM call.
  - If bar 3's close is more than 10% of that range below the midpoint: downtrend -> buy ATM put.
  - Otherwise (bar 3 closed within 10% of the range on either side of the midpoint): no trade.

Entry: at 10:03 ET, buy the 0DTE contract (same day expiry) whose strike is closest to the
  underlying price at that moment, using the first available trade price (c) at/after 10:03.

Exit: first time the option's last-trade price reaches >= 1.5x entry price (50% profit on
  cost) -> sell there. If never reached, exit at the last available trade price of the day
  (i.e. close out at/near market close instead of letting it expire).

Caveat: no NBBO bid/ask is available locally (see README.md in option_history/); this uses
  last-trade price for both entry and exit, which is optimistic for a long-options strategy
  (real fills happen at ask on entry, bid on exit).
"""
import sqlite3
from pathlib import Path

import pandas as pd

DB = Path.home() / "proj" / "option_history" / "qqq_spx_0dte_1m.sqlite"
NY = "America/New_York"

SYMBOLS = {
    "SPX": {"und_sym": "SPX", "opt_prefix": "O:SPXW", "strike_scale": 1000},
    "QQQ": {"und_sym": "QQQ", "opt_prefix": "O:QQQ", "strike_scale": 1000},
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
    """day_df: underlying bars for one day, indexed by minute 't'. Returns 'call', 'put', or None."""
    day_df = day_df.set_index("t")
    try:
        bar0 = day_df.at_time("10:00")
        bar1 = day_df.at_time("10:01")
        bar2 = day_df.at_time("10:02")
    except Exception:
        return None, None
    if len(bar0) != 1 or len(bar1) != 1 or len(bar2) != 1:
        return None, None
    hi = max(bar0["h"].iloc[0], bar1["h"].iloc[0], bar2["h"].iloc[0])
    lo = min(bar0["l"].iloc[0], bar1["l"].iloc[0], bar2["l"].iloc[0])
    rng = hi - lo
    if rng <= 0:
        return None, None
    mid = (hi + lo) / 2
    c2 = bar2["c"].iloc[0]
    if c2 > mid + SIGNAL_THRESHOLD * rng:
        return "call", c2
    elif c2 < mid - SIGNAL_THRESHOLD * rng:
        return "put", c2
    return None, None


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
    # e.g. O:SPXW260814C07395000 -> right='C', strike=7395.000
    rest = contract[len(prefix):]  # YYMMDD + C/P + strike(8 digits)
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


def run_trade(con, day, contract, entry_ts_floor):
    ticks = pd.read_sql(
        "select ts, c from opt_1m where day=? and contract=? order by ts",
        con, params=(day, contract),
    )
    ticks = ticks.dropna(subset=["c"])
    ticks = ticks[ticks["ts"] >= entry_ts_floor]
    if ticks.empty:
        return None
    entry_price = ticks.iloc[0]["c"]
    entry_ts = ticks.iloc[0]["ts"]
    if entry_price <= 0:
        return None
    target = entry_price * 1.5
    after = ticks.iloc[1:]
    hit = after[after["c"] >= target]
    if not hit.empty:
        exit_price = hit.iloc[0]["c"]
        exit_ts = hit.iloc[0]["ts"]
        hit_target = True
    else:
        exit_price = ticks.iloc[-1]["c"]
        exit_ts = ticks.iloc[-1]["ts"]
        hit_target = False
    pnl_pct = (exit_price - entry_price) / entry_price
    return {
        "entry_ts": entry_ts, "exit_ts": exit_ts,
        "entry_price": entry_price, "exit_price": exit_price,
        "hit_target": hit_target, "pnl_pct": pnl_pct,
    }


def backtest_symbol(con, label, cfg):
    und = load_underlying(con, cfg["und_sym"])
    trades = []
    for day, day_df in und.groupby("day"):
        signal, _ = get_signal_for_day(day_df)
        if signal is None:
            continue
        spot = get_entry_spot(day_df)
        if spot is None:
            continue
        right_letter = "C" if signal == "call" else "P"
        contract = pick_atm_contract(con, day, cfg["opt_prefix"], right_letter, spot)
        if contract is None:
            continue
        # entry floor: 10:03 ET of that day, in ms
        entry_dt = day_df["t"].iloc[0].normalize() + pd.Timedelta(hours=10, minutes=3)
        entry_ts_floor = int(entry_dt.tz_convert("UTC").timestamp() * 1000)
        trade = run_trade(con, day, contract, entry_ts_floor)
        if trade is None:
            continue
        trade.update({"day": day, "symbol": label, "signal": signal, "contract": contract, "spot": spot})
        trades.append(trade)
    return pd.DataFrame(trades)


def summarize(df, label):
    if df.empty:
        print(f"\n=== {label}: no trades ===")
        return
    n = len(df)
    wins = (df["pnl_pct"] > 0).sum()
    hit_target = df["hit_target"].sum()
    avg = df["pnl_pct"].mean()
    median = df["pnl_pct"].median()
    sum_pnl = df["pnl_pct"].sum()  # equal fixed $ risked per trade, not reinvested
    worst = df["pnl_pct"].min()
    print(f"\n=== {label}: {n} trades ===")
    print(f"  win rate: {wins}/{n} = {wins/n:.1%}")
    print(f"  hit 50% target: {hit_target}/{n} = {hit_target/n:.1%}")
    print(f"  avg pnl per trade: {avg:.1%}  median: {median:.1%}  worst: {worst:.1%}")
    print(f"  sum of pnl_pct over all trades (equal $ per trade, not reinvested): {sum_pnl:.1%}")
    print(f"  calls: {(df['signal']=='call').sum()}  puts: {(df['signal']=='put').sum()}")
    by_signal = df.groupby("signal")["pnl_pct"].agg(["count", "mean", lambda s: (s > 0).mean()])
    by_signal.columns = ["count", "avg_pnl", "win_rate"]
    print(by_signal)


def main():
    con = sqlite3.connect(DB)
    all_trades = {}
    for label, cfg in SYMBOLS.items():
        df = backtest_symbol(con, label, cfg)
        all_trades[label] = df
        summarize(df, label)
        out = Path(__file__).parent / f"trades_{label.lower()}.csv"
        df.to_csv(out, index=False)
        print(f"  -> saved {out}")
    con.close()


if __name__ == "__main__":
    main()
