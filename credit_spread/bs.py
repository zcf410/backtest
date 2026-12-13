"""Minimal Black-Scholes: put delta, and closed-form strike for a target delta.

No real per-strike IV surface is available (neither local data nor the OWL
bars API carries bid/ask or IV), so every strike on a given day/symbol is
priced off a single flat IV input (VIX for SPY, VIX again for QQQ since VXN
isn't served) -- a flat-skew approximation, not a real smile.
"""
import math

R = 0.045  # flat risk-free rate assumption


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p):
    """Acklam's rational approximation to the inverse normal CDF."""
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00]
    p_low, p_high = 0.02425, 1 - 0.02425
    if p < p_low:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
               ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1)
    elif p <= p_high:
        q = p - 0.5
        r = q*q
        return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / \
               (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1)
    else:
        q = math.sqrt(-2 * math.log(1 - p))
        return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
                ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1)


def put_delta(S, K, T, sigma, r=R):
    """T in years, sigma annualized (e.g. 0.18 for 18%)."""
    if T <= 0 or sigma <= 0:
        return -1.0 if K > S else 0.0
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    return _norm_cdf(d1) - 1.0


def strike_for_put_delta(S, target_delta, T, sigma, r=R):
    """Closed-form strike K such that put_delta(S,K,T,sigma) == target_delta."""
    if T <= 0 or sigma <= 0:
        return S
    d1 = _norm_ppf(1 + target_delta)  # N(d1) = 1 + target_delta (target_delta is negative)
    K = S * math.exp((r + 0.5 * sigma * sigma) * T - d1 * sigma * math.sqrt(T))
    return K


def call_delta(S, K, T, sigma, r=R):
    """call_delta = put_delta + 1 (same d1, no dividend yield term -- same
    flat-skew/no-dividend approximation as put_delta above)."""
    if T <= 0 or sigma <= 0:
        return 1.0 if K < S else 0.0
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    return _norm_cdf(d1)


def strike_for_call_delta(S, target_delta, T, sigma, r=R):
    """Closed-form strike K such that call_delta(S,K,T,sigma) == target_delta
    (target_delta positive, e.g. 0.16 for a ~16-delta OTM call)."""
    if T <= 0 or sigma <= 0:
        return S
    d1 = _norm_ppf(target_delta)  # N(d1) = target_delta
    K = S * math.exp((r + 0.5 * sigma * sigma) * T - d1 * sigma * math.sqrt(T))
    return K


if __name__ == "__main__":
    S, T, sigma = 580.0, 45/365, 0.18
    K = strike_for_put_delta(S, -0.16, T, sigma)
    print("target K for -0.16 delta:", round(K, 2))
    print("check delta at that K:", round(put_delta(S, K, T, sigma), 4))
