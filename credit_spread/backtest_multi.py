"""
Currently the strategy only ever holds ONE position per symbol at a time --
a new signal-qualifying day is simply skipped while a position is still open
(backtest.py's run_symbol, via position_open_until). This tests relaxing
that: track a LIST of concurrently-open positions per symbol instead of a
single slot, capped at max_concurrent (None = unlimited stacking).

Same entry signal, strike targeting, sizing formula, and exit rule (50%
profit target / 21 DTE time stop) as the single-position version -- the only
change is allowing more than one open position to exist for the same symbol
at once.

Each position's exit (date/credit/reason) is resolved ONCE, immediately at
entry, by scanning its own combined price series forward from entry to
expiry -- exactly like the single-position run_symbol does. Earlier draft of
this script instead re-checked each open position's exit only on days the
OUTER day-walk (sig_df's dates) happened to land on, which silently broke:
sig_df has real gaps (e.g. a VIX data hole stretches a whole month in
Nov 2020) unrelated to the option's own trading days, so a position could
sail straight through its own exit_date without the outer walk ever
revisiting a date inside its combined series -- confirmed directly: one SPY
position opened 2020-10-13 with time_stop 2020-11-06 never closed in a whole
6-year run, consuming the rest of the backtest at max_concurrent=1 and
cutting total trades from the expected ~72 down to 7. Precomputing the exit
up front avoids ever needing that date-coincidence.

Sizing caveat (reported alongside P&L, not hidden): each NEW position is
still sized off the same 5%-of-$100k risk cap / Kelly formula independently
of what's already open -- it does not shrink to account for existing
exposure, so aggregate margin at risk scales up roughly linearly with
however many positions happen to stack at once. max_margin_outstanding below
is the actual peak dollar amount that was ever tied up at one time.
"""
import datetime as dt
import json
import math
from pathlib import Path

import pandas as pd

from owl_client import get_bars
from bs import strike_for_put_delta
from backtest import (
    bars_to_df, build_daily_signals, ivp_tier, next_friday_near_dte,
    resolve_strike_contract, fetch_leg_series, deep_history,
    ACCOUNT, RISK_CAP_PCT, KELLY_BASE_PCT, TARGET_DELTA, WIDTH_PCT_OF_SPOT,
    TARGET_DTE, TIME_STOP_DTE, PROFIT_TARGET_PCT, MULT,
)

HERE = Path(__file__).parent


def run_symbol_multi(label, root, und_df, sig_df, fixed_width=None, max_concurrent=None):
    trades = []
    open_positions = []  # each dict carries its own precomputed exit_date/exit_credit/exit_reason
    max_margin_outstanding = 0.0

    for d in sig_df.index:
        # 1. close anything whose precomputed exit_date has arrived -- strictly AFTER
        #    exit_date, not >=, to match run_symbol's position_open_until semantics
        #    (d <= position_open_until skips the exit day itself too, so no same-day
        #    re-entry into a slot that just freed up)
        still_open = []
        for pos in open_positions:
            if d > pos["exit_date"]:
                pnl_per_contract = (pos["entry_credit"] - pos["exit_credit"]) * MULT
                pnl_total = pnl_per_contract * pos["contracts"]
                trades.append({
                    "symbol": label, "entry_date": str(pos["entry_date"]), "exit_date": str(pos["exit_date"]),
                    "expiry": str(pos["expiry"]), "ivp": pos["ivp"], "vrp": pos["vrp"], "ivp_mult": pos["ivp_mult"],
                    "spot_entry": pos["spot_entry"], "vix_entry": pos["vix_entry"], "short_strike": pos["short_k"],
                    "long_strike": pos["long_k"], "width": pos["width"], "entry_credit": pos["entry_credit"],
                    "exit_credit": pos["exit_credit"], "contracts": pos["contracts"],
                    "pnl_per_contract": pnl_per_contract, "pnl_total": pnl_total, "exit_reason": pos["exit_reason"],
                    "dte_held": (pos["exit_date"] - pos["entry_date"]).days,
                })
            else:
                still_open.append(pos)
        open_positions = still_open

        # 2. maybe open a new position today
        if max_concurrent is not None and len(open_positions) >= max_concurrent:
            continue
        row = sig_df.loc[d]
        ivp, vrp, spot, vix = row["ivp"], row["vrp"], row["spot"], row["vix"]
        mult = ivp_tier(ivp)
        if mult is None or not (vrp > 1):
            continue

        expiry = next_friday_near_dte(d, TARGET_DTE)
        T = (expiry - d).days / 365.0
        sigma = vix / 100.0
        width = fixed_width if fixed_width is not None else max(1, round(spot * WIDTH_PCT_OF_SPOT))

        short_target = strike_for_put_delta(spot, -abs(TARGET_DELTA), T, sigma)
        short_sym, short_k, _ = resolve_strike_contract(root, expiry, "P", short_target, d)
        if short_sym is None:
            continue
        long_sym, long_k, _ = resolve_strike_contract(root, expiry, "P", short_k - width, d)
        if long_sym is None:
            continue

        short_full = fetch_leg_series(short_sym, d, expiry)
        long_full = fetch_leg_series(long_sym, d, expiry)
        if short_full.empty or d not in short_full.index or d not in long_full.index:
            continue

        entry_credit = short_full.loc[d, "c"] - long_full.loc[d, "c"]
        if entry_credit <= 0:
            continue
        # Same bad-print guard as backtest.py's run_symbol (a ~16-delta OTM spread should
        # never collect anywhere near its full width in credit) -- this file has its own
        # separate entry/exit logic, so the fix doesn't come along for free just by
        # importing from backtest.py; confirmed this file needed it independently.
        if entry_credit > width * 0.9:
            continue
        max_loss = (width - entry_credit) * MULT
        if max_loss <= 0:
            continue
        risk_cap_contracts = math.floor((ACCOUNT * RISK_CAP_PCT) / max_loss)
        kelly_contracts = math.floor((ACCOUNT * KELLY_BASE_PCT * mult) / max_loss)
        contracts = min(risk_cap_contracts, kelly_contracts)
        if contracts < 1:
            continue

        combined = short_full[["c"]].rename(columns={"c": "s"}).join(
            long_full[["c"]].rename(columns={"c": "l"}), how="inner")
        combined = combined[(combined.index > d) & (combined.index <= expiry)]
        combined = combined[combined["s"] >= combined["l"]]

        time_stop_date = expiry - dt.timedelta(days=TIME_STOP_DTE)
        exit_date, exit_credit, exit_reason = None, None, None
        for dd, r2 in combined.iterrows():
            # Same cap as backtest.py's run_symbol -- a vertical spread's value can never
            # exceed its width (both legs same underlying/expiry), so a higher reading is
            # only a stale/bad print, same root cause as the entry-side guard above.
            cur_value = min(r2["s"] - r2["l"], width)
            if cur_value <= entry_credit * (1 - PROFIT_TARGET_PCT):
                exit_date, exit_credit, exit_reason = dd, cur_value, "profit_target"
                break
            if dd >= time_stop_date:
                exit_date, exit_credit, exit_reason = dd, cur_value, "time_stop"
                break
        if exit_date is None:
            if combined.empty:
                continue
            exit_date = combined.index[-1]
            last = combined.iloc[-1]
            exit_credit = min(last["s"] - last["l"], width)
            exit_reason = "data_end"

        open_positions.append({
            "entry_date": d, "expiry": expiry, "ivp": ivp, "vrp": vrp, "ivp_mult": mult,
            "spot_entry": spot, "vix_entry": vix, "short_k": short_k, "long_k": long_k, "width": width,
            "entry_credit": entry_credit, "contracts": contracts,
            "exit_date": exit_date, "exit_credit": exit_credit, "exit_reason": exit_reason,
            "margin": max_loss * contracts,
        })
        max_margin_outstanding = max(max_margin_outstanding, sum(p["margin"] for p in open_positions))

    return pd.DataFrame(trades), max_margin_outstanding


def max_drawdown_dollar(tdf):
    """Peak-to-trough on the cumulative P&L curve by exit date -- same method as
    rebuild_report_data.py's max_drawdown_from_series, just computed directly from
    a trades DataFrame instead of a pre-built cum_series."""
    if tdf.empty:
        return 0.0
    daily = tdf.groupby("exit_date")["pnl_total"].sum().sort_index()
    cum = daily.cumsum()
    peak = cum.cummax()
    dd = (cum - peak).min()
    return abs(dd) if dd < 0 else 0.0


def pf_stats(tdf, max_margin):
    n = len(tdf)
    if n == 0:
        return dict(n=0, win_rate=None, profit_factor=None, sum_pnl=0, max_margin=max_margin, max_dd_dollar=0.0)
    wins = tdf[tdf.pnl_total > 0]
    losses = tdf[tdf.pnl_total <= 0]
    loss_sum = losses.pnl_total.sum()
    pf = wins.pnl_total.sum() / abs(loss_sum) if loss_sum != 0 else float("inf")
    return dict(n=n, win_rate=len(wins) / n, profit_factor=pf, sum_pnl=float(tdf.pnl_total.sum()),
                max_margin=float(max_margin), max_dd_dollar=float(max_drawdown_dollar(tdf)))


def main():
    today = dt.date.today()
    print("fetching SPY/QQQ/SPX + VIX history...")
    spy_bars = deep_history("SPY", dt.date(2019, 1, 1), today) + get_bars("SPY", period="1d", limit=5000)["bars"]
    vix_bars = deep_history("VIX", dt.date(2019, 1, 1), today) + get_bars("VIX", period="1d", limit=5000)["bars"]
    # bare limit=5000 calls silently truncate QQQ/SPX history (confirmed live 2026-11-23,
    # same fix already applied to backtest.py's main() / run_spx.py) -- deep_history's
    # chunked from/to is what actually returns dense, current-to-2019 history.
    qqq_bars = deep_history("QQQ", dt.date(2019, 1, 1), today) + get_bars("QQQ", period="1d", limit=5000)["bars"]
    spx_bars = deep_history("SPX", dt.date(2019, 1, 1), today) + get_bars("SPX", period="1d", limit=5000)["bars"]
    spy_df, qqq_df, spx_df = bars_to_df(spy_bars), bars_to_df(qqq_bars), bars_to_df(spx_bars)
    vix_df = bars_to_df(vix_bars)

    spy_sig = build_daily_signals(spy_df, vix_df)
    qqq_sig = build_daily_signals(qqq_df, vix_df)
    spx_sig = build_daily_signals(spx_df, vix_df)

    symbols = [
        ("SPY", "SPY", spy_df, spy_sig, None), ("QQQ", "QQQ", qqq_df, qqq_sig, None),
        ("SPX", "SPXW", spx_df, spx_sig, 20),
    ]
    caps = [1, 2, 3, 5, None]

    results = {"SPY": [], "QQQ": [], "SPX": []}
    all_trades = []
    for cap in caps:
        cap_label = cap if cap is not None else "unlimited"
        for label, root, und_df, sig_df, fw in symbols:
            tdf, max_margin = run_symbol_multi(label, root, und_df, sig_df, fixed_width=fw, max_concurrent=cap)
            stats = pf_stats(tdf, max_margin)
            stats["max_concurrent"] = cap
            results[label].append(stats)
            if stats["n"]:
                print(f"  {label} max_concurrent={cap_label}: n={stats['n']} pf={stats['profit_factor']:.2f} "
                      f"sum_pnl=${stats['sum_pnl']:.0f} max_margin_outstanding=${stats['max_margin']:.0f} "
                      f"max_dd=${stats['max_dd_dollar']:.0f}")
            else:
                print(f"  {label} max_concurrent={cap_label}: no trades")
            if not tdf.empty:
                tagged = tdf.copy()
                tagged["max_concurrent"] = str(cap_label)
                all_trades.append(tagged)

    (HERE / "multi_position_sweep.json").write_text(json.dumps(results, indent=2, default=str))
    print("\nsaved multi_position_sweep.json")

    combined = pd.concat(all_trades, ignore_index=True).sort_values(["max_concurrent", "entry_date", "symbol"])
    combined.to_csv(HERE / "multi_position_trades.csv", index=False)
    (HERE / "multi_position_trades.json").write_text(
        json.dumps({"trades": combined.to_dict(orient="records")}, default=str))
    print(f"saved multi_position_trades.json/csv ({len(combined)} total trade-rows across all cap levels)")


if __name__ == "__main__":
    main()
