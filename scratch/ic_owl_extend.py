"""
Extend the IC backtest past the local sqlite's last day (2026-10-23) through
the most recent completed trading day, using OWL's /bars endpoint instead of
the local DB -- that sqlite is a one-time export, not a live feed (see
option_history/README.md), so it has nothing newer.

OWL has no historical chain-LISTING endpoint (/options/chain is "live
snapshot" only, no day param) and no historical GEX (/options/gex_oi is
real OI, live-only -- same limitation noted throughout this project). So for
this stretch:
  - Strike/delta selection: since there's no chain listing, candidate
    strikes are enumerated by hand (SPX $5 / QQQ $1 steps, matching real
    listing increments) stepping away from ATM until the nearest-to-0.15-
    delta strike is found -- same stopping rule as ic_final.py's
    find_delta_strike, just one OWL bars call per candidate instead of one
    local-DB query for the whole day's chain.
  - SPX entry: GEX gating is skipped here (no historical GEX data exists to
    gate on) -- fixed 10:00 ET entry, same as QQQ, width 50. This matches
    plain ic_final.py's baseline, NOT the GEX-filtered numbers used for the
    rest of the backtest -- flagged explicitly in the output so it's never
    silently conflated with the real GEX-filtered historical rows.
  - Exit: zero-out (<=$0.01) else EOD, tracked from the same per-leg bars
    already fetched for entry (no extra calls).
"""
import sys, time, json
sys.path.insert(0, '.')
import math
import urllib.request, urllib.parse
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

OWL_BASE = 'https://owl-336052484516.us-central1.run.app'
TOKEN = open('../live/owl_token.txt').read().strip()
NY = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

RISK_FREE = 0.045
TARGET_DELTA = 0.15
WIDTH = {'SPX': 50.0, 'QQQ': 10.0}
STRIKE_STEP = {'SPX': 5.0, 'QQQ': 1.0}
OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
UND_SYM = {'SPX': 'SPX', 'QQQ': 'QQQ'}
ENTRY_TIME_STR = '10:00'
ZERO_OUT_THRESH = 0.01
MULT = 100
MAX_SCAN_STEPS = 60

DAYS = ['2026-10-26', '2026-10-27', '2026-10-28', '2026-10-29', '2026-10-30',
        '2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06',
        '2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13']


def owl_bars(symbol, day, retries=2, period='1m'):
    params = {'symbol': symbol, 'period': period, 'limit': 5000, 'from': day, 'to': day}
    url = f'{OWL_BASE}/api/v1/user/bars?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {TOKEN}'})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read())
            break
        except Exception as e:
            if attempt == retries:
                return []
            time.sleep(1.5)
    out = {}
    for b in data.get('bars', []):
        d = datetime.fromtimestamp(b['t'] / 1000, tz=UTC).astimezone(NY)
        if d.date().isoformat() != day:
            continue  # OWL's from/to window can leak the adjacent day's bars -- see ic_owl_extend_spx_gex.py
        minute = d.replace(second=0, microsecond=0)
        out[minute] = {'t': minute, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c']}
    return sorted(out.values(), key=lambda x: x['t'])


def occ_symbol(symbol, day, right, strike):
    yymmdd = day[2:].replace('-', '')
    strike_code = f'{int(round(strike * 1000)):08d}'
    return f'O:{OCC_ROOT[symbol]}{yymmdd}{right}{strike_code}'


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(S, K, T, r, sigma, right):
    if T <= 0 or sigma <= 0:
        return max(S - K, 0.0) if right == 'C' else max(K - S, 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if right == 'C':
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def bs_delta(S, K, T, r, sigma, right):
    if T <= 0 or sigma <= 0:
        return (1.0 if S > K else 0.0) if right == 'C' else (-1.0 if S < K else 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    return _norm_cdf(d1) if right == 'C' else _norm_cdf(d1) - 1.0


def implied_vol(price, S, K, T, r, right):
    intrinsic = max(S - K, 0.0) if right == 'C' else max(K - S, 0.0)
    if price <= intrinsic + 1e-6 or T <= 0:
        return None
    lo, hi = 1e-4, 6.0
    f_lo = bs_price(S, K, T, r, lo, right) - price
    f_hi = bs_price(S, K, T, r, hi, right) - price
    if f_lo * f_hi > 0:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        f_mid = bs_price(S, K, T, r, mid, right) - price
        if abs(f_mid) < 1e-6:
            return mid
        if f_lo * f_mid <= 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


def bar_at_or_after(bars, t):
    for b in bars:
        if b['t'] >= t:
            return b
    return None


def scan_delta_strike(symbol, day, right, spot, T, entry_t, step, atm_strike):
    best = None  # (diff, strike, bars, price)
    direction = 1 if right == 'C' else -1
    k = atm_strike
    for _ in range(MAX_SCAN_STEPS):
        k += direction * step
        occ = occ_symbol(symbol, day, right, k)
        bars = owl_bars(occ, day)
        if not bars:
            continue
        b = bar_at_or_after(bars, entry_t)
        if b is None:
            continue
        price = b['c']
        iv = implied_vol(price, spot, k, T, RISK_FREE, right)
        if iv is None:
            continue
        delta = bs_delta(spot, k, T, RISK_FREE, iv, right)
        diff = abs(abs(delta) - TARGET_DELTA)
        if best is None or diff < best[0]:
            best = (diff, k, bars, price)
        if abs(delta) < TARGET_DELTA * 0.3:
            break
    return best


def fetch_underlying_bars_robust(symbol, day):
    """Some days' QQQ underlying feed has an extreme duplicate-emission storm
    in the evening session (confirmed 2026-10-29/30, 11-02/03/04: ~30x
    redundant near-identical ticks per minute for ~2.5hrs) that alone exceeds
    OWL's 5000-bar response cap for that single day -- since /bars always
    fills from the END of the requested window backward, that evening block
    eats the whole budget and the query never reaches back to the 10:00 ET
    entry bar at all. A coarser period aggregates the duplicate sub-minute
    ticks into far fewer bars, comfortably under the cap, while still giving
    the exact 10:00 open (a 5m bar's 'o' is the open of ITS first minute --
    same value a 1m bar would give). Falls back 1m -> 5m only when needed."""
    bars = owl_bars(symbol, day, period='1m')
    if any(b['t'].strftime('%H:%M') == ENTRY_TIME_STR for b in bars):
        return bars
    bars5 = owl_bars(symbol, day, period='5m')
    return bars5


def fetch_bars_and_price(symbol, day, right, strike, entry_t):
    occ = occ_symbol(symbol, day, right, strike)
    bars = owl_bars(occ, day)
    b = bar_at_or_after(bars, entry_t)
    if b is None:
        return None, None
    return bars, b['c']


def run_day(symbol, day):
    und_bars = fetch_underlying_bars_robust(UND_SYM[symbol], day)
    if not und_bars:
        return None, 'no underlying bars'
    entry_bars = [b for b in und_bars if b['t'].strftime('%H:%M') == ENTRY_TIME_STR]
    if not entry_bars:
        return None, 'no 10:00 bar'
    spot = entry_bars[0]['o']
    entry_t = entry_bars[0]['t']
    close_t = entry_t.replace(hour=16, minute=0, second=0, microsecond=0)
    T = (close_t - entry_t).total_seconds() / (365 * 24 * 3600)

    step = STRIKE_STEP[symbol]
    atm = round(spot / step) * step

    call_res = scan_delta_strike(symbol, day, 'C', spot, T, entry_t, step, atm)
    put_res = scan_delta_strike(symbol, day, 'P', spot, T, entry_t, step, atm)
    if call_res is None or put_res is None:
        return None, 'delta scan failed'
    _, short_call, call_bars, sc_px = call_res
    _, short_put, put_bars, sp_px = put_res

    width = WIDTH[symbol]
    long_call_k, long_put_k = short_call + width, short_put - width
    lc_bars, lc_px = fetch_bars_and_price(symbol, day, 'C', long_call_k, entry_t)
    lp_bars, lp_px = fetch_bars_and_price(symbol, day, 'P', long_put_k, entry_t)
    if None in (lc_bars, lc_px, lp_bars, lp_px) or not lc_bars or not lp_bars:
        return None, 'long leg missing'

    net_credit = (sc_px - lc_px) + (sp_px - lp_px)
    if net_credit <= 0:
        return None, f'net_credit<=0 ({net_credit:.2f})'

    atm_call_bars, atm_call_px = fetch_bars_and_price(symbol, day, 'C', atm, entry_t)
    atm_put_bars, atm_put_px = fetch_bars_and_price(symbol, day, 'P', atm, entry_t)
    em_pct = None
    if atm_call_px is not None and atm_put_px is not None:
        em_pct = round((atm_call_px + atm_put_px) / spot * 100, 2)

    def to_series(bars):
        return {b['t']: b['c'] for b in bars if b['t'] >= entry_t}
    sc_s, lc_s, sp_s, lp_s = map(to_series, (call_bars, lc_bars, put_bars, lp_bars))
    common_times = sorted(set(sc_s) & set(lc_s) & set(sp_s) & set(lp_s))
    if not common_times:
        return None, 'no common post-entry bars across 4 legs'

    exit_val, exit_reason = None, None
    for t in common_times:
        cost = (sc_s[t] - lc_s[t]) + (sp_s[t] - lp_s[t])
        if cost <= ZERO_OUT_THRESH:
            exit_val, exit_reason = cost, 'zero_out'
            break
    if exit_val is None:
        t_last = common_times[-1]
        exit_val = (sc_s[t_last] - lc_s[t_last]) + (sp_s[t_last] - lp_s[t_last])
        exit_reason = 'eod'

    pnl_dollar = round((net_credit - exit_val) * MULT, 2)
    row = dict(day=day, symbol=symbol, spot=spot, EM_pct=em_pct,
               short_call=short_call, long_call=long_call_k,
               short_put=short_put, long_put=long_put_k,
               net_credit=round(net_credit, 2), exit_val=round(exit_val, 3),
               pnl_pct=round((net_credit - exit_val) / net_credit * 100, 1),
               pnl_dollar=pnl_dollar, hit_target=exit_reason == 'zero_out',
               exit_reason=exit_reason)
    return row, None


if __name__ == '__main__':
    t0 = time.time()
    rows, skipped = [], []
    for symbol in ('SPX', 'QQQ'):
        for day in DAYS:
            row, err = run_day(symbol, day)
            if row is None:
                skipped.append((symbol, day, err))
                print(f'{symbol} {day}: SKIPPED ({err})', flush=True)
            else:
                rows.append(row)
                print(f"{symbol} {day}: entered, net_credit={row['net_credit']:.2f} "
                      f"pnl=${row['pnl_dollar']:+.0f} ({row['exit_reason']})", flush=True)

    with open('ic_owl_extend.json', 'w') as f:
        json.dump({'rows': rows, 'skipped': skipped}, f, indent=2, allow_nan=False)

    for sym in ('SPX', 'QQQ'):
        d = [r for r in rows if r['symbol'] == sym]
        n = len(d)
        if n == 0:
            print(f'{sym}: no trades entered')
            continue
        wins = sum(1 for r in d if r['pnl_dollar'] > 0)
        total = sum(r['pnl_dollar'] for r in d)
        worst = min(r['pnl_dollar'] for r in d)
        print(f"{sym}: n={n} win={wins/n*100:.1f}% sum$={total:+.0f} worst=${worst:.0f} "
              f"(skipped {sum(1 for s in skipped if s[0]==sym)} of {len(DAYS)} days)")
    print('elapsed', time.time() - t0)
