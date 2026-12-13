"""
Extend the Iron-Condor "IC Combined" backtest (ic_combined/ic_combined_data.json,
the delta-0.10 pipeline that matches live trade_ic.py and is the literal source of
blended_portfolio_data.json's Iron-Condor numbers) past the local-DB cutoff of
2026-10-23 through 2026-11-27, using OWL synthetic (BS-implied) option pricing --
same methodology already used and validated for the (separate, delta-0.15, legacy)
ic_final_strategy_data.json extension in ic_owl_extend.py / ic_owl_extend_spx_gex.py.

Three pieces, mirroring live/trade_ic.py's CURRENT config exactly:
  1. Main sleeve SPX: GEX-gated at 10:00/10:30/11:00/11:30/12:00 ET checkpoints,
     delta 0.10, width 50. NOTE: the 11:10 range-fallback entry that
     ic_owl_extend_spx_gex.py modeled was reverted in trade_ic.py (confirmed in
     scratch/ic_merge_extension.py's docstring) -- so this script has NO fallback,
     pure GEX-checkpoint-or-skip, matching the live bot today.
  2. Main sleeve QQQ: fixed 10:00 ET entry, no GEX gate (USE_GEX['QQQ']=False in
     both trade_ic.py and ic_delta010_fixed.py), delta 0.10, width 10.
  3. Overlay sleeve (both symbols): fixed 13:00 ET entry, side = 'call' if
     13:00 spot >= 09:30 open else 'put', delta 0.10, single-side 2-leg spread,
     width same as main. OVERLAY_USE_GEX is {'SPX': False, 'QQQ': False} in the
     CURRENT live bot (GEX gating was found to be a net drag for the overlay at
     delta 0.10 -- see trade_ic.py's own comment) -- so neither symbol is
     GEX-filtered here, unlike the older ic_afternoon_delta010_gex.py template.

Exit (all sleeves): zero-out (cost-to-close <= $0.01) else last common bar of the
day as an EOD-flatten proxy (matches EOD_FLATTEN_TIME=15:45 ET close-enough,
same convention as every other OWL-extension script in this project).

2026-11-26 (Thanksgiving) is excluded -- market closed. 2026-11-07 is NOT a
trading day (Saturday) -- confirmed via date arithmetic, not included.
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
TARGET_DELTA = 0.10
WIDTH = {'SPX': 50.0, 'QQQ': 10.0}
STRIKE_STEP = {'SPX': 5.0, 'QQQ': 1.0}
OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}
ZERO_OUT_THRESH = 0.01
MULT = 100
MAX_SCAN_STEPS = 60
STRIKE_BAND_PCT = 0.05
GEX_CHECKPOINTS = ['10:00', '10:30', '11:00', '11:30', '12:00']
OVERLAY_TIME = '13:00'

# All weekdays 2026-10-26 .. 2026-11-27, minus Thanksgiving (11-26).
DAYS = ['2026-10-26', '2026-10-27', '2026-10-28', '2026-10-29', '2026-10-30',
        '2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06',
        '2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13',
        '2026-11-16', '2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20',
        '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-27']

_bars_cache = {}  # occ symbol -> list of bars for the CURRENT (symbol, day)


def owl_bars_v(symbol, day, retries=2, period='1m'):
    params = {'symbol': symbol, 'period': period, 'limit': 5000, 'from': day,
              'to': (date.fromisoformat(day) + timedelta(days=1)).isoformat()}
    url = f'{OWL_BASE}/api/v1/user/bars?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {TOKEN}'})
    data = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read())
            break
        except Exception:
            if attempt == retries:
                return []
            time.sleep(1.5)
    out = {}
    for b in data.get('bars', []):
        d = datetime.fromtimestamp(b['t'] / 1000, tz=UTC).astimezone(NY)
        if d.date().isoformat() != day:
            continue  # OWL from/to window can leak adjacent-day bars sharing a clock time
        minute = d.replace(second=0, microsecond=0)
        out[minute] = {'t': minute, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c'], 'v': b.get('v') or 0.0}
    return sorted(out.values(), key=lambda x: x['t'])


def underlying_bars_robust(symbol, day, need_time_str):
    bars = owl_bars_v(symbol, day, period='1m')
    if any(b['t'].strftime('%H:%M') == need_time_str for b in bars):
        return bars
    return owl_bars_v(symbol, day, period='5m')


def occ_symbol(symbol, day, right, strike):
    yymmdd = day[2:].replace('-', '')
    strike_code = f'{int(round(strike * 1000)):08d}'
    return f'O:{OCC_ROOT[symbol]}{yymmdd}{right}{strike_code}'


def cached_bars(symbol, day, right, strike):
    occ = occ_symbol(symbol, day, right, strike)
    if occ not in _bars_cache:
        _bars_cache[occ] = owl_bars_v(occ, day)
    return _bars_cache[occ]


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


def bs_gamma(S, K, T, r, sigma):
    if T <= 0 or sigma <= 0:
        return 0.0
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    return math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi) / (S * sigma * math.sqrt(T))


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


def bar_at_or_before(bars, t):
    out = None
    for b in bars:
        if b['t'] > t:
            break
        out = b
    return out


def compute_gex(symbol, day, spot, checkpoint_t, strikes_universe):
    lo, hi = spot * (1 - STRIKE_BAND_PCT), spot * (1 + STRIKE_BAND_PCT)
    total = 0.0
    T = (checkpoint_t.replace(hour=16, minute=0, second=0, microsecond=0) - checkpoint_t).total_seconds() / (365 * 24 * 3600)
    any_data = False
    for right, strike in strikes_universe:
        if not (lo <= strike <= hi):
            continue
        bars = cached_bars(symbol, day, right, strike)
        if not bars:
            continue
        vol = sum(b['v'] for b in bars if b['t'] <= checkpoint_t)
        if vol <= 0:
            continue
        pb = bar_at_or_before(bars, checkpoint_t)
        if pb is None:
            continue
        any_data = True
        iv = implied_vol(pb['c'], spot, strike, T, RISK_FREE, right)
        if iv is None:
            continue
        gamma = bs_gamma(spot, strike, T, RISK_FREE, iv)
        total += (1.0 if right == 'C' else -1.0) * gamma * vol
    return total if any_data else None


def scan_delta_strike(symbol, day, right, spot, T, entry_t, step, atm_strike):
    best = None
    direction = 1 if right == 'C' else -1
    k = atm_strike
    for _ in range(MAX_SCAN_STEPS):
        k += direction * step
        bars = cached_bars(symbol, day, right, k)
        if not bars:
            continue
        b = bar_at_or_after(bars, entry_t)
        if b is None:
            continue
        iv = implied_vol(b['c'], spot, k, T, RISK_FREE, right)
        if iv is None:
            continue
        delta = bs_delta(spot, k, T, RISK_FREE, iv, right)
        diff = abs(abs(delta) - TARGET_DELTA)
        if best is None or diff < best[0]:
            best = (diff, k, bars, b['c'])
        if abs(delta) < TARGET_DELTA * 0.3:
            break
    return best


def price_leg(bars, entry_t):
    b = bar_at_or_after(bars, entry_t)
    return b['c'] if b is not None else None


def build_trade_row(symbol, day, spot, entry_t, entry_reason):
    T = (entry_t.replace(hour=16, minute=0, second=0, microsecond=0) - entry_t).total_seconds() / (365 * 24 * 3600)
    if T <= 0:
        return None, 'entry after close'
    step = STRIKE_STEP[symbol]
    atm = round(spot / step) * step

    call_res = scan_delta_strike(symbol, day, 'C', spot, T, entry_t, step, atm)
    put_res = scan_delta_strike(symbol, day, 'P', spot, T, entry_t, step, atm)
    if call_res is None or put_res is None:
        return None, f'delta scan failed (entry via {entry_reason})'
    _, short_call, call_bars, sc_px = call_res
    _, short_put, put_bars, sp_px = put_res

    width = WIDTH[symbol]
    long_call_k, long_put_k = short_call + width, short_put - width
    lc_bars, lp_bars = cached_bars(symbol, day, 'C', long_call_k), cached_bars(symbol, day, 'P', long_put_k)
    lc_px, lp_px = price_leg(lc_bars, entry_t), price_leg(lp_bars, entry_t)
    if not lc_bars or not lp_bars or lc_px is None or lp_px is None:
        return None, f'long leg missing (entry via {entry_reason})'

    net_credit = (sc_px - lc_px) + (sp_px - lp_px)
    if net_credit <= 0:
        return None, f'net_credit<=0 ({net_credit:.2f}, entry via {entry_reason})'

    atm_call_bars, atm_put_bars = cached_bars(symbol, day, 'C', atm), cached_bars(symbol, day, 'P', atm)
    atm_call_px, atm_put_px = price_leg(atm_call_bars, entry_t), price_leg(atm_put_bars, entry_t)
    em_pct = round((atm_call_px + atm_put_px) / spot * 100, 2) if (atm_call_px is not None and atm_put_px is not None) else None

    def to_series(bars):
        return {b['t']: b['c'] for b in bars if b['t'] >= entry_t}
    sc_s, lc_s, sp_s, lp_s = map(to_series, (call_bars, lc_bars, put_bars, lp_bars))
    common_times = sorted(set(sc_s) & set(lc_s) & set(sp_s) & set(lp_s))
    if not common_times:
        return None, f'no common post-entry bars (entry via {entry_reason})'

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
               pnl_dollar=pnl_dollar, hit_target=exit_reason == 'zero_out', exit_reason=exit_reason,
               entry_time=entry_t.strftime('%H:%M'), entry_reason=entry_reason)
    return row, None


def build_overlay_row(symbol, day, open_spot, spot, entry_t):
    T = (entry_t.replace(hour=16, minute=0, second=0, microsecond=0) - entry_t).total_seconds() / (365 * 24 * 3600)
    if T <= 0:
        return None, 'entry after close'
    side = 'call' if spot >= open_spot else 'put'
    right = 'C' if side == 'call' else 'P'
    step = STRIKE_STEP[symbol]
    atm = round(spot / step) * step

    short_res = scan_delta_strike(symbol, day, right, spot, T, entry_t, step, atm)
    if short_res is None:
        return None, f'delta scan failed (side={side})'
    _, short_k, short_bars, short_px = short_res

    width = WIDTH[symbol]
    long_k = short_k + width if side == 'call' else short_k - width
    long_bars = cached_bars(symbol, day, right, long_k)
    long_px = price_leg(long_bars, entry_t)
    if not long_bars or long_px is None:
        return None, f'long leg missing (side={side})'

    net_credit = round(short_px - long_px, 2)
    if net_credit <= 0:
        return None, f'net_credit<=0 ({net_credit:.2f}, side={side})'

    def to_series(bars):
        return {b['t']: b['c'] for b in bars if b['t'] >= entry_t}
    s_s, l_s = to_series(short_bars), to_series(long_bars)
    common_times = sorted(set(s_s) & set(l_s))
    if not common_times:
        return None, f'no common post-entry bars (side={side})'

    exit_val, exit_reason = None, None
    for t in common_times:
        cost = s_s[t] - l_s[t]
        if cost <= ZERO_OUT_THRESH:
            exit_val, exit_reason = cost, 'zero_out'
            break
    if exit_val is None:
        t_last = common_times[-1]
        exit_val = s_s[t_last] - l_s[t_last]
        exit_reason = 'eod'

    pnl_dollar = round((net_credit - exit_val) * MULT, 2)
    short_call = short_k if side == 'call' else None
    long_call = long_k if side == 'call' else None
    short_put = short_k if side == 'put' else None
    long_put = long_k if side == 'put' else None
    row = dict(day=day, symbol=symbol, spot=spot, open_spot=open_spot, em=None, em_pct=None, side=side,
               short_call=short_call, long_call=long_call, short_put=short_put, long_put=long_put,
               net_credit=net_credit, exit_val=round(exit_val, 3),
               pnl_pct=round((net_credit - exit_val) / net_credit * 100, 1),
               pnl_dollar=pnl_dollar, hit_target=exit_reason == 'zero_out', exit_reason=exit_reason)
    return row, None


def find_main_entry_spx(day, und_bars):
    by_time = {b['t'].strftime('%H:%M'): b for b in und_bars}
    available = [by_time[cp] for cp in GEX_CHECKPOINTS if cp in by_time]
    if not available:
        return None, 'no checkpoint bars available at all'

    spots = [b['o'] for b in available]
    universe_lo, universe_hi = min(spots) * (1 - STRIKE_BAND_PCT - 0.005), max(spots) * (1 + STRIKE_BAND_PCT + 0.005)
    strikes_universe = []
    k = math.floor(universe_lo / STRIKE_STEP['SPX']) * STRIKE_STEP['SPX']
    while k <= universe_hi:
        strikes_universe.append(('C', k))
        strikes_universe.append(('P', k))
        k += STRIKE_STEP['SPX']

    for cp in GEX_CHECKPOINTS:
        cp_bar = by_time.get(cp)
        if cp_bar is None:
            continue
        gex = compute_gex('SPX', day, cp_bar['o'], cp_bar['t'], strikes_universe)
        if gex is not None and gex > 0:
            return (cp_bar['t'], cp_bar['o'], f'gex_positive({gex:.2f})@{cp}'), None
    return None, 'gex never positive by 12:00 -- day skipped'


def run_main_spx(day):
    _bars_cache.clear()
    und_bars = owl_bars_v('SPX', day, period='1m')
    if not und_bars:
        return None, 'no underlying bars'
    found, err = find_main_entry_spx(day, und_bars)
    if found is None:
        return None, err
    entry_t, spot, entry_reason = found
    return build_trade_row('SPX', day, spot, entry_t, entry_reason)


def run_main_qqq(day):
    _bars_cache.clear()
    und_bars = underlying_bars_robust('QQQ', day, '10:00')
    if not und_bars:
        return None, 'no underlying bars'
    entry_bars = [b for b in und_bars if b['t'].strftime('%H:%M') == '10:00']
    if not entry_bars:
        return None, 'no 10:00 bar'
    return build_trade_row('QQQ', day, entry_bars[0]['o'], entry_bars[0]['t'], 'fixed_10:00')


def run_overlay(symbol, day):
    _bars_cache.clear()
    need = '13:00' if symbol == 'SPX' else '10:00'  # QQQ robustness-check key reused; 13:00 checked directly below
    und_bars = owl_bars_v(symbol, day, period='1m')
    if not und_bars or not any(b['t'].strftime('%H:%M') == '13:00' for b in und_bars):
        und_bars5 = owl_bars_v(symbol, day, period='5m')
        if und_bars5:
            und_bars = und_bars5
    by_time = {b['t'].strftime('%H:%M'): b for b in und_bars}
    open_bar, entry_bar = by_time.get('09:30'), by_time.get('13:00')
    if open_bar is None or entry_bar is None:
        return None, 'missing 09:30 or 13:00 bar'
    return build_overlay_row(symbol, day, open_bar['o'], entry_bar['o'], entry_bar['t'])


if __name__ == '__main__':
    t0 = time.time()
    results = {'main_spx': [], 'main_qqq': [], 'overlay': []}
    skipped = {'main_spx': [], 'main_qqq': [], 'overlay': []}

    for day in DAYS:
        row, err = run_main_spx(day)
        if row: results['main_spx'].append(row)
        else: skipped['main_spx'].append((day, err))
        print(f'main_spx {day}: {"OK " + str(row["pnl_dollar"]) if row else "SKIP " + err}', flush=True)

    for day in DAYS:
        row, err = run_main_qqq(day)
        if row: results['main_qqq'].append(row)
        else: skipped['main_qqq'].append((day, err))
        print(f'main_qqq {day}: {"OK " + str(row["pnl_dollar"]) if row else "SKIP " + err}', flush=True)

    for symbol in ('SPX', 'QQQ'):
        for day in DAYS:
            row, err = run_overlay(symbol, day)
            if row: results['overlay'].append(row)
            else: skipped['overlay'].append((symbol, day, err))
            print(f'overlay {symbol} {day}: {"OK " + str(row["pnl_dollar"]) if row else "SKIP " + err}', flush=True)

    with open('ic_combined_extend_nov.json', 'w') as f:
        json.dump({'results': results, 'skipped': skipped}, f, indent=2, allow_nan=False)
    print('\nelapsed', time.time() - t0)
    for k, v in results.items():
        n = len(v)
        if n:
            wins = sum(1 for r in v if r['pnl_dollar'] > 0)
            total = sum(r['pnl_dollar'] for r in v)
            print(f'{k}: n={n} win={wins/n*100:.1f}% sum$={total:+.0f}')
        else:
            print(f'{k}: no trades')
