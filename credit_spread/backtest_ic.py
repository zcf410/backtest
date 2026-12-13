"""
Variant test: Iron Condor instead of put-only. Same entry signal (IVP tier +
VRP>1), same sizing framework, same exit rule (50% profit target / 21 DTE
time stop) as backtest.py's run_symbol -- the only change is shorting a
symmetric ~16-delta call spread alongside the ~16-delta put spread and
managing both sides as one combined position (closes together, not adjusted
independently per side).

Sizing simplification: max_loss = (width - combined_credit) * 100, same
formula as the put-only version. This is exact for an IC with equal put/call
widths -- price can only breach one side at expiration, so max loss is
bounded by that one side, just reduced by the OTHER side's credit too.

Same data-quality guard as backtest.py: a short leg's price can never be
below its paired long leg's (bad/stale print otherwise) -- filtered on both
the put and call legs independently.
"""
import datetime as dt
import json
import math
from pathlib import Path

import pandas as pd

from owl_client import get_bars
from bs import strike_for_put_delta, strike_for_call_delta
from backtest import (
    bars_to_df, build_daily_signals, ivp_tier, next_friday_near_dte,
    resolve_strike_contract, fetch_leg_series, deep_history,
    ACCOUNT, RISK_CAP_PCT, KELLY_BASE_PCT, TARGET_DELTA, WIDTH_PCT_OF_SPOT,
    TARGET_DTE, TIME_STOP_DTE, PROFIT_TARGET_PCT, MULT,
)

HERE = Path(__file__).parent


def run_symbol_ic(label, root, und_df, sig_df, fixed_width=None):
    trades = []
    skipped_ivp = 0
    i = 0
    dates = sig_df.index.to_list()
    position_open_until = None

    while i < len(dates):
        d = dates[i]
        if position_open_until is not None and d <= position_open_until:
            i += 1
            continue
        row = sig_df.loc[d]
        ivp, vrp, spot, vix = row["ivp"], row["vrp"], row["spot"], row["vix"]
        mult = ivp_tier(ivp)
        if mult is None:
            skipped_ivp += 1
            i += 1
            continue
        if not (vrp > 1):
            i += 1
            continue

        expiry = next_friday_near_dte(d, TARGET_DTE)
        T = (expiry - d).days / 365.0
        sigma = vix / 100.0
        width = fixed_width if fixed_width is not None else max(1, round(spot * WIDTH_PCT_OF_SPOT))

        put_short_target = strike_for_put_delta(spot, -abs(TARGET_DELTA), T, sigma)
        put_short_sym, put_short_k, _ = resolve_strike_contract(root, expiry, "P", put_short_target, d)
        if put_short_sym is None:
            i += 1
            continue
        put_long_sym, put_long_k, _ = resolve_strike_contract(root, expiry, "P", put_short_k - width, d)
        if put_long_sym is None:
            i += 1
            continue

        call_short_target = strike_for_call_delta(spot, abs(TARGET_DELTA), T, sigma)
        call_short_sym, call_short_k, _ = resolve_strike_contract(root, expiry, "C", call_short_target, d)
        if call_short_sym is None:
            i += 1
            continue
        call_long_sym, call_long_k, _ = resolve_strike_contract(root, expiry, "C", call_short_k + width, d)
        if call_long_sym is None:
            i += 1
            continue

        put_short_full = fetch_leg_series(put_short_sym, d, expiry)
        put_long_full = fetch_leg_series(put_long_sym, d, expiry)
        call_short_full = fetch_leg_series(call_short_sym, d, expiry)
        call_long_full = fetch_leg_series(call_long_sym, d, expiry)
        if (put_short_full.empty or put_long_full.empty or call_short_full.empty or call_long_full.empty
                or d not in put_short_full.index or d not in put_long_full.index
                or d not in call_short_full.index or d not in call_long_full.index):
            i += 1
            continue

        put_credit = put_short_full.loc[d, "c"] - put_long_full.loc[d, "c"]
        call_credit = call_short_full.loc[d, "c"] - call_long_full.loc[d, "c"]
        if put_credit <= 0 or call_credit <= 0:
            i += 1
            continue
        entry_credit = put_credit + call_credit

        max_loss = (width - entry_credit) * MULT
        if max_loss <= 0:
            i += 1
            continue
        risk_cap_contracts = math.floor((ACCOUNT * RISK_CAP_PCT) / max_loss)
        kelly_contracts = math.floor((ACCOUNT * KELLY_BASE_PCT * mult) / max_loss)
        contracts = min(risk_cap_contracts, kelly_contracts)
        if contracts < 1:
            i += 1
            continue

        time_stop_date = expiry - dt.timedelta(days=TIME_STOP_DTE)
        combined = (
            put_short_full[["c"]].rename(columns={"c": "ps"})
            .join(put_long_full[["c"]].rename(columns={"c": "pl"}), how="inner")
            .join(call_short_full[["c"]].rename(columns={"c": "cs"}), how="inner")
            .join(call_long_full[["c"]].rename(columns={"c": "cl"}), how="inner")
        )
        combined = combined[(combined.index > d) & (combined.index <= expiry)]
        combined = combined[(combined["ps"] >= combined["pl"]) & (combined["cs"] >= combined["cl"])]

        exit_date, exit_credit, exit_reason = None, None, None
        for dd, r2 in combined.iterrows():
            cur_value = (r2["ps"] - r2["pl"]) + (r2["cs"] - r2["cl"])
            if cur_value <= entry_credit * (1 - PROFIT_TARGET_PCT):
                exit_date, exit_credit, exit_reason = dd, cur_value, "profit_target"
                break
            if dd >= time_stop_date:
                exit_date, exit_credit, exit_reason = dd, cur_value, "time_stop"
                break
        if exit_date is None:
            if combined.empty:
                i += 1
                continue
            last = combined.iloc[-1]
            exit_date = combined.index[-1]
            exit_credit = (last["ps"] - last["pl"]) + (last["cs"] - last["cl"])
            exit_reason = "data_end"

        pnl_per_contract = (entry_credit - exit_credit) * MULT
        pnl_total = pnl_per_contract * contracts

        trades.append({
            "symbol": label, "entry_date": str(d), "exit_date": str(exit_date), "expiry": str(expiry),
            "ivp": ivp, "vrp": vrp, "ivp_mult": mult, "spot_entry": spot, "vix_entry": vix,
            "put_short_strike": put_short_k, "put_long_strike": put_long_k,
            "call_short_strike": call_short_k, "call_long_strike": call_long_k, "width": width,
            "put_credit": put_credit, "call_credit": call_credit, "entry_credit": entry_credit,
            "exit_credit": exit_credit, "contracts": contracts, "pnl_per_contract": pnl_per_contract,
            "pnl_total": pnl_total, "exit_reason": exit_reason, "dte_held": (exit_date - d).days,
        })
        position_open_until = exit_date
        i += 1

    return pd.DataFrame(trades), skipped_ivp


def pf_line(label, tdf):
    n = len(tdf)
    if n == 0:
        return f"{label}: no trades", dict(n=0)
    wins = tdf[tdf.pnl_total > 0]
    losses = tdf[tdf.pnl_total <= 0]
    loss_sum = losses.pnl_total.sum()
    pf = wins.pnl_total.sum() / abs(loss_sum) if loss_sum != 0 else float("inf")
    stats = dict(n=n, win_rate=len(wins) / n, profit_factor=pf, sum_pnl=float(tdf.pnl_total.sum()),
                 avg_hold=float(tdf.dte_held.mean()), avg_contracts=float(tdf.contracts.mean()))
    line = (f"{label}: n={n} win={stats['win_rate']:.1%} pf={pf:.2f} sum_pnl=${stats['sum_pnl']:.0f} "
            f"avg_hold={stats['avg_hold']:.0f}d avg_contracts={stats['avg_contracts']:.1f}")
    return line, stats


def main():
    print("fetching underlying + VIX history...")
    today = dt.date.today()
    spy_bars = deep_history("SPY", dt.date(2019, 1, 1), today) + get_bars("SPY", period="1d", limit=5000)["bars"]
    vix_bars = deep_history("VIX", dt.date(2019, 1, 1), today) + get_bars("VIX", period="1d", limit=5000)["bars"]
    qqq_d = get_bars("QQQ", period="1d", limit=5000)
    spx_d = get_bars("SPX", period="1d", limit=5000)
    spy_df, qqq_df, spx_df = bars_to_df(spy_bars), bars_to_df(qqq_d["bars"]), bars_to_df(spx_d["bars"])
    vix_df = bars_to_df(vix_bars)

    spy_sig = build_daily_signals(spy_df, vix_df)
    qqq_sig = build_daily_signals(qqq_df, vix_df)
    spx_sig = build_daily_signals(spx_df, vix_df)

    results = {}
    for label, root, und_df, sig_df, fw in [
        ("SPY", "SPY", spy_df, spy_sig, None),
        ("QQQ", "QQQ", qqq_df, qqq_sig, None),
        ("SPX", "SPXW", spx_df, spx_sig, 20),
    ]:
        print(f"\nrunning {label} iron condor...")
        tdf, skipped = run_symbol_ic(label, root, und_df, sig_df, fixed_width=fw)
        tdf.to_csv(HERE / f"trades_ic_{label.lower()}.csv", index=False)
        line, stats = pf_line(label, tdf)
        print(f"{label}: {skipped} days skipped on IVP<30")
        print(line)
        results[label] = stats

    (HERE / "ic_compare.json").write_text(json.dumps(results, indent=2, default=str))
    print("\nsaved ic_compare.json")


if __name__ == "__main__":
    main()
