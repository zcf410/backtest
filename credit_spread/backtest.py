"""
45 DTE bull put spread backtest, per the user's rules:

Entry (strategy/scanner.py):
  IVP tier -> size multiplier: >65 -> 1.25x, 45-65 -> 1.0x, 30-45 -> 0.65x, <30 -> skip (hard stop)
  VRP = IV/HV30 > 1 required
  (macro calendar: advisory only in the spec, doesn't block -- not modeled)

Sizing (strategy/kelly_positioner.py):
  contracts = min(5% account risk cap, 16% x IVP-multiplier "Kelly" margin) / margin-per-spread

Exit (monitor/exit_monitor.py):
  +50% of max credit captured -> close. Else forced close at 21 DTE.

Hedge advisor: advisory only, not modeled (no auto order).

Data-source caveats (both apply across this whole backtest):
  - No real bid/ask anywhere available (confirmed: neither the local DB nor the
    OWL bars API carries NBBO) -> both legs priced off last-trade daily close.
  - No real per-strike IV surface -> IV proxy is VIX (flat-skew assumption,
    same for SPY and QQQ since VXN isn't served by this API).
"""
import datetime as dt
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from owl_client import get_bars
from bs import put_delta, strike_for_put_delta, R

HERE = Path(__file__).parent
ACCOUNT = 100_000.0
RISK_CAP_PCT = 0.05
KELLY_BASE_PCT = 0.16
TARGET_DELTA = -0.16
WIDTH_PCT_OF_SPOT = 0.01  # spread width ~= 1% of spot, rounded to nearest $1
TARGET_DTE = 45
TIME_STOP_DTE = 21
PROFIT_TARGET_PCT = 0.50
MULT = 100  # $ per option point


def deep_history(symbol, start, end, chunk_days=60):
    """A plain limit=5000 (no from/to) request only returns ~the last few years
    densely, padded with sparse stray cached points further back -- chunked
    from/to requests are what actually return dense historical coverage."""
    all_bars = []
    cur = start
    while cur < end:
        nxt = min(cur + dt.timedelta(days=chunk_days), end)
        try:
            d = get_bars(symbol, period="1d", from_=str(cur), to=str(nxt))
            all_bars.extend(d["bars"])
        except RuntimeError as e:
            # A handful of far-dated/illiquid option contracts time out on every retry
            # rather than returning a clean empty result (confirmed live 2026-11-23 on
            # O:SPXW200828P02850000) -- callers already treat a short/empty leg series as
            # "no data, skip this day" (see run_symbol's short_full.empty check), so drop
            # this one chunk instead of crashing the whole historical fetch.
            print(f'deep_history: {symbol} {cur}..{nxt} failed ({e}); skipping this chunk.')
        cur = nxt + dt.timedelta(days=1)
    return all_bars


def bars_to_df(bars):
    df = pd.DataFrame(bars)
    if df.empty:
        return df
    df["date"] = df["t"].apply(lambda t: dt.datetime.utcfromtimestamp(t / 1000).date())
    df = df.sort_values("t").drop_duplicates(subset="date", keep="last")
    return df.set_index("date").sort_index()


def ivp_tier(ivp):
    if ivp > 65:
        return 1.25
    elif ivp >= 45:
        return 1.0
    elif ivp >= 30:
        return 0.65
    return None  # hard stop


def build_daily_signals(und_df, vix_df):
    """Returns a DataFrame indexed by date with hv30, ivp, vrp, spot columns."""
    df = und_df[["c"]].rename(columns={"c": "spot"}).copy()
    logret = np.log(df["spot"] / df["spot"].shift(1))
    df["hv30"] = logret.rolling(30).std() * math.sqrt(252) * 100  # annualized %, same units as VIX

    vix = vix_df[["c"]].rename(columns={"c": "vix"})
    df = df.join(vix, how="left")
    df["vix"] = df["vix"].ffill()

    df["ivp"] = df["vix"].rolling(252).apply(
        lambda w: 100.0 * (w < w.iloc[-1]).sum() / (len(w) - 1) if len(w) > 1 else np.nan,
        raw=False,
    )
    df["vrp"] = df["vix"] / df["hv30"]
    return df.dropna(subset=["hv30", "ivp", "vrp"])


def next_friday_near_dte(entry_date, target_dte):
    target = entry_date + dt.timedelta(days=target_dte)
    offset = (4 - target.weekday()) % 7  # Friday = 4
    f1 = target + dt.timedelta(days=offset)
    f0 = f1 - dt.timedelta(days=7)
    return f0 if abs((f0 - entry_date).days - target_dte) <= abs((f1 - entry_date).days - target_dte) else f1


def occ_symbol(root, expiry, right, strike):
    yy = expiry.strftime("%y%m%d")
    strike_i = int(round(strike * 1000))
    return f"O:{root}{yy}{right}{strike_i:08d}"


def resolve_strike_contract(root, expiry, right, target_strike, anchor_date, max_walk=6):
    """Round target_strike to the nearest $1 and verify the contract actually
    has a trade print within a few days of anchor_date; if not, walk +/-$1."""
    base = round(target_strike)
    for step in range(0, max_walk + 1):
        for k in ({base} if step == 0 else {base - step, base + step}):
            if k <= 0:
                continue
            sym = occ_symbol(root, expiry, right, k)
            d = get_bars(sym, period="1d", from_=str(anchor_date), to=str(anchor_date + dt.timedelta(days=4)))
            if d["bars"]:
                return sym, k, bars_to_df(d["bars"])
    return None, None, None


def fetch_leg_series(symbol, start, end):
    """Wide from/to ranges silently truncate (same bug as deep_history needed
    to work around for SPY/VIX) -- chunk in ~20-day windows and concatenate."""
    bars = deep_history(symbol, start, end + dt.timedelta(days=2), chunk_days=20)
    return bars_to_df(bars)


def run_symbol(label, root, und_df, sig_df, use_profit_target=True, use_time_stop=True, fixed_width=None,
               min_credit_ratio=None, require_uptrend_sma=None):
    """require_uptrend_sma: if set (e.g. 50), only enter when spot is above its own
    trailing N-day SMA -- a trend filter motivated by the strategy's measured
    positive correlation to its own underlying's monthly return (see market_corr.py):
    it already does worse when the market falls, so this tries skipping entries
    that start out already below trend instead of just living with that exposure."""
    trades = []
    skipped_ivp = 0
    i = 0
    dates = sig_df.index.to_list()
    position_open_until = None
    sma_series = und_df["c"].rolling(require_uptrend_sma).mean() if require_uptrend_sma else None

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
        if sma_series is not None:
            sma = sma_series.loc[d] if d in sma_series.index else float("nan")
            if pd.isna(sma) or spot <= sma:
                i += 1
                continue
        if not (vrp > 1):
            i += 1
            continue

        expiry = next_friday_near_dte(d, TARGET_DTE)
        T = (expiry - d).days / 365.0
        sigma = vix / 100.0

        short_target = strike_for_put_delta(spot, TARGET_DELTA, T, sigma)
        short_sym, short_k, short_series = resolve_strike_contract(root, expiry, "P", short_target, d)
        if short_sym is None:
            i += 1
            continue

        width = fixed_width if fixed_width is not None else max(1, round(spot * WIDTH_PCT_OF_SPOT))
        long_target = short_k - width
        long_sym, long_k, long_series = resolve_strike_contract(root, expiry, "P", long_target, d)
        if long_sym is None:
            i += 1
            continue

        short_full = fetch_leg_series(short_sym, d, expiry)
        long_full = fetch_leg_series(long_sym, d, expiry)
        if short_full.empty or d not in short_full.index or d not in long_full.index:
            i += 1
            continue

        entry_short = short_full.loc[d, "c"]
        entry_long = long_full.loc[d, "c"]
        entry_credit = entry_short - entry_long
        if entry_credit <= 0:
            i += 1
            continue
        # A ~16-delta OTM short strike should never collect anywhere close to the full
        # width in credit -- even in a stress move the long leg keeps some value. Confirmed
        # live 2026-11-24: a 2022-04-12 SPX 4075/4060 (width=10) entry read entry_credit=9.98
        # (spot was ~4393, both strikes deep OTM) -- a stale/bad print on the long leg, same
        # root cause as the short_c>=long_c and value<=width guards above, just surfacing at
        # a narrower test width where max_loss collapses toward zero and blows up sizing
        # (2499 contracts, a single fabricated $1.55M "win"). Reject entries above 90% of
        # width as economically implausible rather than a real fill.
        if entry_credit > width * 0.9:
            i += 1
            continue
        if min_credit_ratio is not None and (entry_credit / width) < min_credit_ratio:
            i += 1
            continue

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
        combined = short_full[["c"]].rename(columns={"c": "short_c"}).join(
            long_full[["c"]].rename(columns={"c": "long_c"}), how="inner"
        )
        combined = combined[(combined.index > d) & (combined.index <= expiry)]
        # a higher-strike put must always be worth >= a lower-strike put (same
        # underlying/expiry) -- short_c < long_c is only possible from a bad or
        # stale last-trade print on one leg (no NBBO to cross-check against),
        # never a real spread value. Drop those ticks rather than act on them.
        combined = combined[combined["short_c"] >= combined["long_c"]]

        # A vertical spread's value can never exceed its width -- both legs are the same
        # underlying/expiry, so once both are deep ITM they move in lockstep and the spread
        # converges to exactly `width`, never beyond it. A reading above that is only
        # possible from a stale/bad last-trade print on one leg (no real bid/ask to cross-
        # check against -- same caveat as the short_c>=long_c filter above, just the other
        # direction). Confirmed live 2026-11-23: a 2020-03-10 SPXW 3225/3205 (width=20)
        # exit print read $92.51 -- mathematically impossible for a 20-point-wide spread,
        # and it would have inflated that trade's loss ~5x (from a real worst-case of
        # ~$1,685/contract to a reported $8,936/contract) had it gone uncapped.
        exit_date, exit_credit, exit_reason = None, None, None
        for dd, r2 in combined.iterrows():
            cur_value = min(r2["short_c"] - r2["long_c"], width)
            if use_profit_target and cur_value <= entry_credit * (1 - PROFIT_TARGET_PCT):
                exit_date, exit_credit, exit_reason = dd, cur_value, "profit_target"
                break
            if use_time_stop and dd >= time_stop_date:
                exit_date, exit_credit, exit_reason = dd, cur_value, "time_stop"
                break
        if exit_date is None:
            if combined.empty:
                i += 1
                continue
            exit_date = combined.index[-1]
            exit_credit = min(combined.iloc[-1]["short_c"] - combined.iloc[-1]["long_c"], width)
            exit_reason = "expiry" if not (use_profit_target or use_time_stop) else "data_end"

        pnl_per_contract = (entry_credit - exit_credit) * MULT
        pnl_total = pnl_per_contract * contracts
        hedge_flag = exit_reason == "time_stop" and pnl_per_contract < 0

        trades.append({
            "symbol": label, "entry_date": str(d), "exit_date": str(exit_date),
            "expiry": str(expiry), "ivp": ivp, "vrp": vrp, "ivp_mult": mult,
            "spot_entry": spot, "vix_entry": vix,
            "short_strike": short_k, "long_strike": long_k, "width": width,
            "entry_credit": entry_credit, "exit_credit": exit_credit,
            "contracts": contracts, "pnl_per_contract": pnl_per_contract,
            "pnl_total": pnl_total, "exit_reason": exit_reason,
            "hedge_suggested": hedge_flag, "dte_held": (exit_date - d).days,
        })
        position_open_until = exit_date
        i += 1

    return pd.DataFrame(trades), skipped_ivp


def main():
    print("fetching underlying + VIX history...")
    today = dt.date.today()
    spy_bars = deep_history("SPY", dt.date(2019, 1, 1), today) + get_bars("SPY", period="1d", limit=5000)["bars"]
    vix_bars = deep_history("VIX", dt.date(2019, 1, 1), today) + get_bars("VIX", period="1d", limit=5000)["bars"]
    # QQQ was missing the same deep_history treatment SPY already got -- confirmed live
    # 2026-11-23 the bare limit=5000 call truncates at 2026-10-28 and only starts from
    # 2021-11-01 (same stale-data bug fixed for SPX in run_spx.py and for try_open_position
    # in trade_ivp_BS.py).
    qqq_bars = deep_history("QQQ", dt.date(2019, 1, 1), today) + get_bars("QQQ", period="1d", limit=5000)["bars"]
    spy_df, qqq_df, vix_df = bars_to_df(spy_bars), bars_to_df(qqq_bars), bars_to_df(vix_bars)
    print(f"SPY {spy_df.index[0]}..{spy_df.index[-1]} ({len(spy_df)})")
    print(f"QQQ {qqq_df.index[0]}..{qqq_df.index[-1]} ({len(qqq_df)})")
    print(f"VIX {vix_df.index[0]}..{vix_df.index[-1]} ({len(vix_df)})")

    spy_sig = build_daily_signals(spy_df, vix_df)
    qqq_sig = build_daily_signals(qqq_df, vix_df)
    print(f"SPY signal window: {spy_sig.index[0]}..{spy_sig.index[-1]} ({len(spy_sig)} days)")
    print(f"QQQ signal window: {qqq_sig.index[0]}..{qqq_sig.index[-1]} ({len(qqq_sig)} days)")

    all_trades = []
    for label, root, und_df, sig_df in [("SPY", "SPY", spy_df, spy_sig), ("QQQ", "QQQ", qqq_df, qqq_sig)]:
        print(f"\nrunning {label}...")
        tdf, skipped = run_symbol(label, root, und_df, sig_df)
        print(f"{label}: {len(tdf)} trades, {skipped} days skipped on IVP<30")
        all_trades.append(tdf)

    trades = pd.concat(all_trades, ignore_index=True)
    trades.to_csv(HERE / "credit_spread_trades.csv", index=False)
    print(f"\nsaved {len(trades)} trades to credit_spread_trades.csv")

    for sym, d in trades.groupby("symbol"):
        n = len(d)
        wins = (d["pnl_total"] > 0).sum()
        print(f"\n{sym}: n={n} win={wins/n:.1%} avg_pnl=${d['pnl_total'].mean():.0f} "
              f"sum_pnl=${d['pnl_total'].sum():.0f} avg_hold={d['dte_held'].mean():.0f}d "
              f"hedge_flags={d['hedge_suggested'].sum()}")


if __name__ == "__main__":
    main()
