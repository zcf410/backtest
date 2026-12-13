import sqlite3
from pathlib import Path
import numpy as np
import pandas as pd
from scipy.stats import norm
from scipy.optimize import brentq

DB = Path.home() / "proj" / "option_history" / "qqq_spx_0dte_1m.sqlite"
NY = "America/New_York"

SYMBOLS = {
    "SPX": {"und_sym": "SPX", "opt_prefix": "O:SPXW"},
    "QQQ": {"und_sym": "QQQ", "opt_prefix": "O:QQQ"},
}

RISK_FREE = 0.045


def bs_price(S, K, T, r, sigma, right):
    if T <= 0 or sigma <= 0:
        return max(S - K, 0.0) if right == 'C' else max(K - S, 0.0)
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    d2 = d1 - sigma * np.sqrt(T)
    if right == 'C':
        return S * norm.cdf(d1) - K * np.exp(-r * T) * norm.cdf(d2)
    return K * np.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1)


def bs_delta(S, K, T, r, sigma, right):
    if T <= 0 or sigma <= 0:
        if right == 'C':
            return 1.0 if S > K else 0.0
        return -1.0 if S < K else 0.0
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    return norm.cdf(d1) if right == 'C' else norm.cdf(d1) - 1.0


def implied_vol(price, S, K, T, r, right):
    intrinsic = max(S - K, 0.0) if right == 'C' else max(K - S, 0.0)
    if price <= intrinsic + 1e-6 or T <= 0:
        return None
    try:
        return brentq(lambda sig: bs_price(S, K, T, r, sig, right) - price, 1e-4, 6.0, xtol=1e-6, maxiter=100)
    except ValueError:
        return None


def parse_contract(contract, prefix):
    rest = contract[len(prefix):]
    right = rest[6]
    strike = int(rest[7:]) / 1000.0
    return right, strike


def load_underlying(con, und_sym):
    df = pd.read_sql(
        "select day, ts, o, h, l, c, v from und_1m where sym=? order by day, ts",
        con, params=(und_sym,),
    )
    df["t"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.tz_convert(NY)
    return df


def day_opt_frame(con, day, prefix):
    """All opt_1m rows for this day/prefix, with right/strike parsed, tz-aware time."""
    df = pd.read_sql(
        "select contract, ts, v, c from opt_1m where day=? and contract like ?",
        con, params=(day, prefix + "%"),
    )
    if df.empty:
        return df
    df["right"], df["strike"] = zip(*df["contract"].map(lambda c: parse_contract(c, prefix)))
    df["t"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.tz_convert(NY)
    return df


def bs_gamma(S, K, T, r, sigma):
    if T <= 0 or sigma <= 0:
        return 0.0
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    return norm.pdf(d1) / (S * sigma * np.sqrt(T))


def bs_price_vec(S, K, T, r, sigma, is_call):
    sigma = np.maximum(sigma, 1e-6)
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    d2 = d1 - sigma * np.sqrt(T)
    call = S * norm.cdf(d1) - K * np.exp(-r * T) * norm.cdf(d2)
    put = K * np.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1)
    return np.where(is_call, call, put)


def bs_vega_vec(S, K, T, r, sigma):
    sigma = np.maximum(sigma, 1e-6)
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    return S * norm.pdf(d1) * np.sqrt(T)


def implied_vol_vec(price, S, K, T, r, is_call, n_iter=40):
    """Vectorized Newton-Raphson IV solve. Returns array of IV (NaN where it fails)."""
    intrinsic = np.where(is_call, np.maximum(S - K, 0.0), np.maximum(K - S, 0.0))
    valid = price > intrinsic + 1e-6
    sigma = np.full_like(price, 0.5, dtype=float)
    for _ in range(n_iter):
        px = bs_price_vec(S, K, T, r, sigma, is_call)
        vega = bs_vega_vec(S, K, T, r, sigma)
        vega = np.where(vega < 1e-8, 1e-8, vega)
        step = (px - price) / vega
        sigma = np.clip(sigma - step, 1e-4, 6.0)
    sigma = np.where(valid, sigma, np.nan)
    return sigma


def bs_gamma_vec(S, K, T, r, sigma):
    sigma = np.maximum(sigma, 1e-6)
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    return norm.pdf(d1) / (S * sigma * np.sqrt(T))
