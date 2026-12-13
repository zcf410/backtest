"""
5-min CCI(14) extreme-reversal + 30-min 3-bar trend-structure long-option backtest.
SPX and QQQ, 0DTE (local DB only has same-day-expiry option prints).
Single leg only (naked long call/put, no short leg -- changed from the earlier debit-spread
version per request: "spread改成只有买腿").

Signal (per day, per symbol, first qualifying bar only):
  - 30-min trend structure, PERSISTENT (a state machine over the day's 30-min bars, reset
    fresh each day): starts with no trend. 3 consecutive bars with strictly rising lows
    (low[i-2] < low[i-1] < low[i]) confirm an uptrend, pinning the swing low at low[i-2] (the
    lowest of the 3); 3 consecutive bars with strictly falling highs (high[i-2] > high[i-1] >
    high[i]) confirm a downtrend, pinning the swing high at high[i-2]. Once confirmed, the
    trend stays in effect across subsequent bars until that swing point is broken (a later
    bar's low goes below the pinned swing low for an uptrend, or a later bar's high goes above
    the pinned swing high for a downtrend), at which point it reverts to no-trend until a fresh
    3-bar pattern reconfirms one. (An earlier instantaneous-only version -- trend valid only for
    the single bar where the 3-bar pattern happens to complete -- made the trend state flicker
    constantly and almost never coincided with a CCI reversal; this persistent version is what
    actually gets used.)
  - 5-min CCI(14) (typical price (H+L+C)/3, reset fresh each day -- no cross-day carry,
    consistent with this being a 0DTE strategy): extreme-zone reversal triggers when CCI
    crosses back inside +/-100 after having been beyond it:
      bullish reversal: CCI[t-1] < -100 and CCI[t] >= -100
      bearish reversal: CCI[t-1] >  100 and CCI[t] <=  100
  - Entry fires only when the CCI reversal direction agrees with the prevailing 30-min
    trend (a pullback-is-over entry WITH the trend):
      uptrend + bullish reversal   -> buy call spread
      downtrend + bearish reversal -> buy put spread
    First qualifying bar of the day only (no re-entry same day).

Entry: at the signal bar's close, buy the nearest-available-strike ATM contract (call or put per
  direction), that day's 0DTE expiry. Fill = first opt_1m print at/after the signal timestamp.

Exit: hold to the close (0DTE expires that day) -- payoff computed as intrinsic value from the
  underlying's last 1-min close of the day vs. the strike (not from the option's own last trade
  print, which can be stale/absent near the close).

Data source: local sqlite option_history/qqq_spx_0dte_1m.sqlite (1-min underlying bars +
  1-min option last-trade prints, SPX & QQQ, 2024-10-15 .. 2026-10-23). No synthetic data.
"""
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

DB = Path.home() / "proj" / "option_history" / "qqq_spx_0dte_1m.sqlite"
NY = "America/New_York"

SYMBOLS = {
    "SPX": {"opt_prefix": "O:SPXW"},
    "QQQ": {"opt_prefix": "O:QQQ"},
}

CCI_PERIOD = 14
CCI_EXTREME = 100.0


def load_underlying(con, sym):
    df = pd.read_sql(
        "select day, ts, o, h, l, c, v from und_1m where sym=? order by day, ts",
        con, params=(sym,),
    )
    df["t"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.tz_convert(NY)
    return df


def resample_ohlc(day_df, freq):
    d = day_df.set_index("t")[["o", "h", "l", "c", "v"]]
    out = d.resample(freq, origin="start_day", offset="9h30min", closed="left", label="left").agg(
        {"o": "first", "h": "max", "l": "min", "c": "last", "v": "sum"}
    ).dropna(subset=["o"])
    return out


def compute_cci(bars5):
    tp = (bars5["h"] + bars5["l"] + bars5["c"]) / 3.0
    sma = tp.rolling(CCI_PERIOD).mean()
    meandev = (tp - sma).abs().rolling(CCI_PERIOD).mean()
    cci = (tp - sma) / (0.015 * meandev)
    return cci


def thirty_min_trend_series(bars30):
    """Returns, indexed same as bars30, the PERSISTENT trend state ('up'/'down'/None) as of the
    close of each bar -- a 3-bar pattern confirms a trend which then holds across later bars
    until its pinned swing point is broken. To be looked up by the most recently COMPLETED
    30-min bar at any given time."""
    lo = bars30["l"].values
    hi = bars30["h"].values
    n = len(bars30)
    trend = [None] * n
    state, swing_ref = None, None
    for i in range(n):
        if state == "up":
            if lo[i] < swing_ref:
                state, swing_ref = None, None
        elif state == "down":
            if hi[i] > swing_ref:
                state, swing_ref = None, None
        if state is None and i >= 2:
            if lo[i - 2] < lo[i - 1] < lo[i]:
                state, swing_ref = "up", lo[i - 2]
            elif hi[i - 2] > hi[i - 1] > hi[i]:
                state, swing_ref = "down", hi[i - 2]
        trend[i] = state
    return pd.Series(trend, index=bars30.index)


def current_trend_at(trend30, ts):
    """Most recently completed 30-min bar strictly before ts -> its trend label (or None)."""
    idx = trend30.index[trend30.index < ts]
    if len(idx) == 0:
        return None
    return trend30.loc[idx[-1]]


def find_signal(day_df):
    bars5 = resample_ohlc(day_df, "5min")
    bars30 = resample_ohlc(day_df, "30min")
    if len(bars5) < CCI_PERIOD + 2 or len(bars30) < 3:
        return None
    cci = compute_cci(bars5)
    trend30 = thirty_min_trend_series(bars30)

    for i in range(1, len(bars5)):
        t = bars5.index[i]
        prev_cci, cur_cci = cci.iloc[i - 1], cci.iloc[i]
        if pd.isna(prev_cci) or pd.isna(cur_cci):
            continue
        bullish = prev_cci < -CCI_EXTREME and cur_cci >= -CCI_EXTREME
        bearish = prev_cci > CCI_EXTREME and cur_cci <= CCI_EXTREME
        if not bullish and not bearish:
            continue
        trend = current_trend_at(trend30, t)
        if bullish and trend == "up":
            return {"ts": t, "direction": "call", "spot": bars5["c"].iloc[i]}
        if bearish and trend == "down":
            return {"ts": t, "direction": "put", "spot": bars5["c"].iloc[i]}
    return None


def parse_contract(contract, prefix):
    rest = contract[len(prefix):]
    right = rest[6]
    strike = int(rest[7:]) / 1000.0
    return right, strike


def list_strikes(con, day, prefix, right_letter):
    rows = pd.read_sql(
        "select distinct contract from opt_1m where day=? and contract like ?",
        con, params=(day, prefix + "%"),
    )
    if rows.empty:
        return pd.DataFrame(columns=["contract", "strike"])
    rows["right"], rows["strike"] = zip(*rows["contract"].map(lambda c: parse_contract(c, prefix)))
    rows = rows[rows["right"] == right_letter]
    return rows[["contract", "strike"]]


def nearest_contract(strikes_df, target):
    if strikes_df.empty:
        return None
    d = (strikes_df["strike"] - target).abs()
    return strikes_df.iloc[d.values.argmin()]


def first_tick_at_or_after(con, day, contract, ts_floor_ms):
    rows = pd.read_sql(
        "select ts, c from opt_1m where day=? and contract=? and ts>=? and c is not null order by ts limit 1",
        con, params=(day, contract, ts_floor_ms),
    )
    if rows.empty:
        return None
    return float(rows.iloc[0]["c"])


def backtest_symbol(con, sym, cfg):
    und = load_underlying(con, sym)
    prefix = cfg["opt_prefix"]
    trades = []
    skipped = []
    for day, day_df in und.groupby("day"):
        sig = find_signal(day_df)
        if sig is None:
            continue
        spot = sig["spot"]
        direction = sig["direction"]
        right_letter = "C" if direction == "call" else "P"
        strikes = list_strikes(con, day, prefix, right_letter)
        buy_row = nearest_contract(strikes, spot)
        if buy_row is None:
            skipped.append((day, "no strikes listed"))
            continue

        entry_ts_ms = int(sig["ts"].tz_convert("UTC").timestamp() * 1000)
        buy_entry = first_tick_at_or_after(con, day, buy_row["contract"], entry_ts_ms)
        if buy_entry is None:
            skipped.append((day, "no entry print"))
            continue
        cost = buy_entry

        settle = day_df["c"].iloc[-1]
        buy_strike = buy_row["strike"]
        if direction == "call":
            payoff = max(0.0, settle - buy_strike)
        else:
            payoff = max(0.0, buy_strike - settle)
        pnl = (payoff - cost) * 100

        trades.append({
            "day": day, "symbol": sym, "direction": direction, "signal_ts": sig["ts"],
            "spot_at_signal": round(spot, 2), "strike": buy_strike,
            "cost": round(cost, 2), "settle": settle, "payoff": round(payoff, 2),
            "pnl_dollar": round(pnl, 2),
        })
    return pd.DataFrame(trades), skipped


def summarize(df, label):
    if df.empty:
        print(f"\n=== {label}: no trades ===")
        return
    n = len(df)
    wins = (df["pnl_dollar"] > 0).sum()
    total = df["pnl_dollar"].sum()
    avg = df["pnl_dollar"].mean()
    print(f"\n=== {label}: {n} trades ===")
    print(f"  win rate: {wins}/{n} = {wins/n:.1%}")
    print(f"  total pnl: ${total:,.2f}   avg/trade: ${avg:,.2f}")
    print(f"  calls: {(df['direction']=='call').sum()}  puts: {(df['direction']=='put').sum()}")
    by_dir = df.groupby("direction")["pnl_dollar"].agg(["count", "sum", "mean", lambda s: (s > 0).mean()])
    by_dir.columns = ["count", "sum_pnl", "avg_pnl", "win_rate"]
    print(by_dir)


def main():
    con = sqlite3.connect(DB)
    for sym, cfg in SYMBOLS.items():
        df, skipped = backtest_symbol(con, sym, cfg)
        summarize(df, sym)
        print(f"  skipped days: {len(skipped)}")
        out = Path(__file__).parent / f"trades_cci30_{sym.lower()}.csv"
        df.to_csv(out, index=False)
        print(f"  -> saved {out}")
    con.close()


if __name__ == "__main__":
    main()
