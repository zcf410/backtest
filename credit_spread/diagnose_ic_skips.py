"""
Why does the Iron Condor variant produce fewer trades than put-only? Mirrors
run_symbol / run_symbol_ic's exact control flow (same day-walking, same
position_open_until skip) but tallies WHY each candidate day never became a
trade, instead of just counting totals. Run once per symbol for both variants
side by side so the reasons are directly comparable on the identical signal
series.
"""
import datetime as dt
import math
import json
from collections import Counter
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


def walk_put_only(root, sig_df, fixed_width=None):
    reasons = Counter()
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
            reasons["ivp<30"] += 1
            i += 1
            continue
        if not (vrp > 1):
            reasons["vrp<=1"] += 1
            i += 1
            continue

        expiry = next_friday_near_dte(d, TARGET_DTE)
        T = (expiry - d).days / 365.0
        sigma = vix / 100.0
        width = fixed_width if fixed_width is not None else max(1, round(spot * WIDTH_PCT_OF_SPOT))

        short_target = strike_for_put_delta(spot, -abs(TARGET_DELTA), T, sigma)
        short_sym, short_k, _ = resolve_strike_contract(root, expiry, "P", short_target, d)
        if short_sym is None:
            reasons["put_short_strike_not_found"] += 1
            i += 1
            continue
        long_sym, long_k, _ = resolve_strike_contract(root, expiry, "P", short_k - width, d)
        if long_sym is None:
            reasons["put_long_strike_not_found"] += 1
            i += 1
            continue

        short_full = fetch_leg_series(short_sym, d, expiry)
        long_full = fetch_leg_series(long_sym, d, expiry)
        if short_full.empty or d not in short_full.index or d not in long_full.index:
            reasons["entry_day_price_missing"] += 1
            i += 1
            continue

        entry_credit = short_full.loc[d, "c"] - long_full.loc[d, "c"]
        if entry_credit <= 0:
            reasons["credit<=0"] += 1
            i += 1
            continue

        max_loss = (width - entry_credit) * MULT
        if max_loss <= 0:
            reasons["width<credit"] += 1
            i += 1
            continue
        risk_cap_contracts = math.floor((ACCOUNT * RISK_CAP_PCT) / max_loss)
        kelly_contracts = math.floor((ACCOUNT * KELLY_BASE_PCT * mult) / max_loss)
        contracts = min(risk_cap_contracts, kelly_contracts)
        if contracts < 1:
            reasons["sizing_rounds_to_0"] += 1
            i += 1
            continue

        # trade opens -- find its exit the same way run_symbol does, so the
        # position_open_until skip-ahead matches reality
        combined = short_full[["c"]].rename(columns={"c": "s"}).join(
            long_full[["c"]].rename(columns={"c": "l"}), how="inner")
        combined = combined[(combined.index > d) & (combined.index <= expiry)]
        combined = combined[combined["s"] >= combined["l"]]
        time_stop_date = expiry - dt.timedelta(days=TIME_STOP_DTE)
        exit_date = None
        for dd, r2 in combined.iterrows():
            cur_value = r2["s"] - r2["l"]
            if cur_value <= entry_credit * (1 - PROFIT_TARGET_PCT) or dd >= time_stop_date:
                exit_date = dd
                break
        if exit_date is None:
            if combined.empty:
                reasons["post_entry_price_missing"] += 1
                i += 1
                continue
            exit_date = combined.index[-1]
        reasons["trade_opened"] += 1
        position_open_until = exit_date
        i += 1
    return reasons


def walk_ic(root, sig_df, fixed_width=None):
    reasons = Counter()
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
            reasons["ivp<30"] += 1
            i += 1
            continue
        if not (vrp > 1):
            reasons["vrp<=1"] += 1
            i += 1
            continue

        expiry = next_friday_near_dte(d, TARGET_DTE)
        T = (expiry - d).days / 365.0
        sigma = vix / 100.0
        width = fixed_width if fixed_width is not None else max(1, round(spot * WIDTH_PCT_OF_SPOT))

        put_short_target = strike_for_put_delta(spot, -abs(TARGET_DELTA), T, sigma)
        put_short_sym, put_short_k, _ = resolve_strike_contract(root, expiry, "P", put_short_target, d)
        if put_short_sym is None:
            reasons["put_short_strike_not_found"] += 1
            i += 1
            continue
        put_long_sym, put_long_k, _ = resolve_strike_contract(root, expiry, "P", put_short_k - width, d)
        if put_long_sym is None:
            reasons["put_long_strike_not_found"] += 1
            i += 1
            continue

        call_short_target = strike_for_call_delta(spot, abs(TARGET_DELTA), T, sigma)
        call_short_sym, call_short_k, _ = resolve_strike_contract(root, expiry, "C", call_short_target, d)
        if call_short_sym is None:
            reasons["call_short_strike_not_found"] += 1
            i += 1
            continue
        call_long_sym, call_long_k, _ = resolve_strike_contract(root, expiry, "C", call_short_k + width, d)
        if call_long_sym is None:
            reasons["call_long_strike_not_found"] += 1
            i += 1
            continue

        put_short_full = fetch_leg_series(put_short_sym, d, expiry)
        put_long_full = fetch_leg_series(put_long_sym, d, expiry)
        call_short_full = fetch_leg_series(call_short_sym, d, expiry)
        call_long_full = fetch_leg_series(call_long_sym, d, expiry)
        if (put_short_full.empty or d not in put_short_full.index or d not in put_long_full.index):
            reasons["entry_day_price_missing_put_side"] += 1
            i += 1
            continue
        if (call_short_full.empty or d not in call_short_full.index or d not in call_long_full.index):
            reasons["entry_day_price_missing_call_side"] += 1
            i += 1
            continue

        put_credit = put_short_full.loc[d, "c"] - put_long_full.loc[d, "c"]
        call_credit = call_short_full.loc[d, "c"] - call_long_full.loc[d, "c"]
        if put_credit <= 0:
            reasons["put_credit<=0"] += 1
            i += 1
            continue
        if call_credit <= 0:
            reasons["call_credit<=0"] += 1
            i += 1
            continue
        entry_credit = put_credit + call_credit

        max_loss = (width - entry_credit) * MULT
        if max_loss <= 0:
            reasons["width<credit"] += 1
            i += 1
            continue
        risk_cap_contracts = math.floor((ACCOUNT * RISK_CAP_PCT) / max_loss)
        kelly_contracts = math.floor((ACCOUNT * KELLY_BASE_PCT * mult) / max_loss)
        contracts = min(risk_cap_contracts, kelly_contracts)
        if contracts < 1:
            reasons["sizing_rounds_to_0"] += 1
            i += 1
            continue

        combined = (
            put_short_full[["c"]].rename(columns={"c": "ps"})
            .join(put_long_full[["c"]].rename(columns={"c": "pl"}), how="inner")
            .join(call_short_full[["c"]].rename(columns={"c": "cs"}), how="inner")
            .join(call_long_full[["c"]].rename(columns={"c": "cl"}), how="inner")
        )
        combined = combined[(combined.index > d) & (combined.index <= expiry)]
        combined = combined[(combined["ps"] >= combined["pl"]) & (combined["cs"] >= combined["cl"])]
        time_stop_date = expiry - dt.timedelta(days=TIME_STOP_DTE)
        exit_date = None
        for dd, r2 in combined.iterrows():
            cur_value = (r2["ps"] - r2["pl"]) + (r2["cs"] - r2["cl"])
            if cur_value <= entry_credit * (1 - PROFIT_TARGET_PCT) or dd >= time_stop_date:
                exit_date = dd
                break
        if exit_date is None:
            if combined.empty:
                reasons["post_entry_price_missing"] += 1
                i += 1
                continue
            exit_date = combined.index[-1]
        reasons["trade_opened"] += 1
        position_open_until = exit_date
        i += 1
    return reasons


def main():
    today = dt.date.today()
    print("fetching underlying + VIX history...")
    spy_bars = deep_history("SPY", dt.date(2019, 1, 1), today) + get_bars("SPY", period="1d", limit=5000)["bars"]
    vix_bars = deep_history("VIX", dt.date(2019, 1, 1), today) + get_bars("VIX", period="1d", limit=5000)["bars"]
    qqq_d = get_bars("QQQ", period="1d", limit=5000)
    spx_d = get_bars("SPX", period="1d", limit=5000)
    spy_df, qqq_df, spx_df = bars_to_df(spy_bars), bars_to_df(qqq_d["bars"]), bars_to_df(spx_d["bars"])
    vix_df = bars_to_df(vix_bars)

    spy_sig = build_daily_signals(spy_df, vix_df)
    qqq_sig = build_daily_signals(qqq_df, vix_df)
    spx_sig = build_daily_signals(spx_df, vix_df)

    out = {}
    for label, root, sig_df, fw in [
        ("SPY", "SPY", spy_sig, None), ("QQQ", "QQQ", qqq_sig, None), ("SPX", "SPXW", spx_sig, 20),
    ]:
        print(f"\n=== {label} ===")
        po = walk_put_only(root, sig_df, fixed_width=fw)
        ic = walk_ic(root, sig_df, fixed_width=fw)
        print(f"put-only: {dict(po)}")
        print(f"iron condor: {dict(ic)}")
        out[label] = {"put_only": dict(po), "iron_condor": dict(ic)}

    (HERE / "ic_skip_diagnosis.json").write_text(json.dumps(out, indent=2))
    print("\nsaved ic_skip_diagnosis.json")


if __name__ == "__main__":
    main()
