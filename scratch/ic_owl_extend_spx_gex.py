"""
SPX-only re-run of the OWL extension (2026-10-26 .. 2026-11-13), but using
the SAME home-grown volume-proxy GEX the main (local-DB) backtest uses --
same-day cumulative volume x BS gamma within +-5% of spot, call+/put-,
checked at the 10:00/10:30/11:00/11:30/12:00 checkpoints -- instead of the
fixed-10:00-no-filter simplification ic_owl_extend.py used. Also replicates
the 11:10 range-fallback rule just added to trade_ic.py (no breakout of the
09:30-11:00 opening range -> enter anyway), since that's genuinely part of
the current live entry logic.

QQQ is untouched -- it never used GEX gating (USE_GEX['QQQ']=False, fixed
10:00 entry always), so ic_owl_extend.py's QQQ rows are already correct and
this script doesn't touch QQQ at all.

Efficiency note: computing GEX needs cumulative volume for EVERY strike
within the band at EACH checkpoint, but since we fetch each candidate
strike's FULL-DAY bars (with volume) once, all 5 checkpoints' cumulative
volumes come from that same one fetch (just sum bars up to each
checkpoint's own timestamp) -- no per-checkpoint refetching. The delta-0.15
strike scan also reuses this same per-day cache (same $5/$1 step grid),
so it costs close to nothing extra on top of the GEX fetch.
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
WIDTH = 50.0
STRIKE_STEP = 5.0
OCC_ROOT = 'SPXW'
ZERO_OUT_THRESH = 0.01
MULT = 100
MAX_SCAN_STEPS = 60
STRIKE_BAND_PCT = 0.05          # matches scratch/ic_gex_backtest.py's compute_gex
GEX_CHECKPOINTS = ['10:00', '10:30', '11:00', '11:30', '12:00']
RANGE_START, RANGE_END, RANGE_FALLBACK_CHECK = '09:30', '11:00', '11:10'

DAYS = ['2026-10-26', '2026-10-27', '2026-10-28', '2026-10-29', '2026-10-30',
        '2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06',
        '2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13']

_bars_cache = {}  # occ symbol -> list of {'t','o','h','l','c','v'} for the current day


def owl_bars_v(symbol, day, retries=2):
    params = {'symbol': symbol, 'period': '1m', 'limit': 5000, 'from': day,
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
            # OWL's from/to window isn't a hard boundary -- it can hand back bars from
            # the adjacent day too. find_entry() looks checkpoints up by "HH:MM" only
            # (not full date), so a leaked next-day bar sharing a checkpoint's clock time
            # would silently take precedence over today's real bar. Confirmed live on
            # 2026-10-26: GEX got computed against 2026-10-27's 10:00 data while still
            # labeled as the 26th. Drop anything not dated exactly `day` -- same fix
            # trade_fade.py's fetch_today_bars_owl() already applies for this reason.
            continue
        minute = d.replace(second=0, microsecond=0)
        out[minute] = {'t': minute, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c'], 'v': b.get('v') or 0.0}
    return sorted(out.values(), key=lambda x: x['t'])


def occ_symbol(day, right, strike):
    yymmdd = day[2:].replace('-', '')
    strike_code = f'{int(round(strike * 1000)):08d}'
    return f'O:{OCC_ROOT}{yymmdd}{right}{strike_code}'


def cached_bars(day, right, strike):
    occ = occ_symbol(day, right, strike)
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


def compute_gex(day, spot, checkpoint_t, strikes_universe):
    lo, hi = spot * (1 - STRIKE_BAND_PCT), spot * (1 + STRIKE_BAND_PCT)
    total = 0.0
    T = (checkpoint_t.replace(hour=16, minute=0, second=0, microsecond=0) - checkpoint_t).total_seconds() / (365 * 24 * 3600)
    any_data = False
    for right, strike in strikes_universe:
        if not (lo <= strike <= hi):
            continue
        bars = cached_bars(day, right, strike)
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


def scan_delta_strike(day, right, spot, T, entry_t):
    best = None
    direction = 1 if right == 'C' else -1
    atm = round(spot / STRIKE_STEP) * STRIKE_STEP
    k = atm
    for _ in range(MAX_SCAN_STEPS):
        k += direction * STRIKE_STEP
        bars = cached_bars(day, right, k)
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


def find_entry(day, und_bars):
    """Checks each checkpoint/fallback only if its own bar actually exists --
    a mid-morning feed gap (confirmed on OWL for SPX 2026-11-11/11-12: data
    just stops after 11:00 / 10:02 that day) shouldn't fail the WHOLE day if
    an earlier checkpoint we can actually evaluate already resolves."""
    by_time = {b['t'].strftime('%H:%M'): b for b in und_bars}
    available = [by_time[cp] for cp in GEX_CHECKPOINTS if cp in by_time]
    if not available:
        return None, 'no checkpoint bars available at all'

    spots = [b['o'] for b in available]
    universe_lo, universe_hi = min(spots) * (1 - STRIKE_BAND_PCT - 0.005), max(spots) * (1 + STRIKE_BAND_PCT + 0.005)
    strikes_universe = []
    k = math.floor(universe_lo / STRIKE_STEP) * STRIKE_STEP
    while k <= universe_hi:
        strikes_universe.append(('C', k))
        strikes_universe.append(('P', k))
        k += STRIKE_STEP

    for cp in GEX_CHECKPOINTS[:3]:  # 10:00, 10:30, 11:00
        cp_bar = by_time.get(cp)
        if cp_bar is None:
            continue
        gex = compute_gex(day, cp_bar['o'], cp_bar['t'], strikes_universe)
        if gex is not None and gex > 0:
            return (cp_bar['t'], cp_bar['o'], f'gex_positive({gex:.2f})@{cp}'), None

    range_bars = [b for b in und_bars if RANGE_START <= b['t'].strftime('%H:%M') < RANGE_END]
    fb_bar = by_time.get(RANGE_FALLBACK_CHECK)
    if range_bars and fb_bar:
        range_hi, range_lo = max(b['h'] for b in range_bars), min(b['l'] for b in range_bars)
        post_bars = [b for b in und_bars if RANGE_END <= b['t'].strftime('%H:%M') <= RANGE_FALLBACK_CHECK]
        broke_out = any(b['h'] > range_hi or b['l'] < range_lo for b in post_bars)
        if not broke_out:
            return (fb_bar['t'], fb_bar['o'], 'range_fallback@11:10'), None

    for cp in GEX_CHECKPOINTS[3:]:  # 11:30, 12:00
        cp_bar = by_time.get(cp)
        if cp_bar is None:
            continue
        gex = compute_gex(day, cp_bar['o'], cp_bar['t'], strikes_universe)
        if gex is not None and gex > 0:
            return (cp_bar['t'], cp_bar['o'], f'gex_positive({gex:.2f})@{cp}'), None

    return None, 'gex never positive & no range fallback -- day skipped'


def run_day(day):
    _bars_cache.clear()
    und_bars = owl_bars_v('SPX', day)
    if not und_bars:
        return None, 'no underlying bars'
    found, err = find_entry(day, und_bars)
    if found is None:
        return None, err
    entry_t, spot, entry_reason = found
    T = (entry_t.replace(hour=16, minute=0, second=0, microsecond=0) - entry_t).total_seconds() / (365 * 24 * 3600)

    call_res = scan_delta_strike(day, 'C', spot, T, entry_t)
    put_res = scan_delta_strike(day, 'P', spot, T, entry_t)
    if call_res is None or put_res is None:
        return None, f'delta scan failed (entry via {entry_reason})'
    _, short_call, call_bars, sc_px = call_res
    _, short_put, put_bars, sp_px = put_res

    long_call_k, long_put_k = short_call + WIDTH, short_put - WIDTH
    lc_bars, lp_bars = cached_bars(day, 'C', long_call_k), cached_bars(day, 'P', long_put_k)
    lc_b, lp_b = bar_at_or_after(lc_bars, entry_t), bar_at_or_after(lp_bars, entry_t)
    if not lc_bars or not lp_bars or lc_b is None or lp_b is None:
        return None, f'long leg missing (entry via {entry_reason})'
    lc_px, lp_px = lc_b['c'], lp_b['c']

    net_credit = (sc_px - lc_px) + (sp_px - lp_px)
    if net_credit <= 0:
        return None, f'net_credit<=0 ({net_credit:.2f}, entry via {entry_reason})'

    atm = round(spot / STRIKE_STEP) * STRIKE_STEP
    atm_call_bars, atm_put_bars = cached_bars(day, 'C', atm), cached_bars(day, 'P', atm)
    atm_call_b, atm_put_b = bar_at_or_after(atm_call_bars, entry_t), bar_at_or_after(atm_put_bars, entry_t)
    em_pct = None
    if atm_call_b is not None and atm_put_b is not None:
        em_pct = round((atm_call_b['c'] + atm_put_b['c']) / spot * 100, 2)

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
    row = dict(day=day, symbol='SPX', spot=spot, EM_pct=em_pct, entry_time=entry_t.strftime('%H:%M'),
               entry_reason=entry_reason, short_call=short_call, long_call=long_call_k,
               short_put=short_put, long_put=long_put_k, net_credit=round(net_credit, 2),
               exit_val=round(exit_val, 3), pnl_pct=round((net_credit - exit_val) / net_credit * 100, 1),
               pnl_dollar=pnl_dollar, hit_target=exit_reason == 'zero_out', exit_reason=exit_reason)
    return row, None


if __name__ == '__main__':
    t0 = time.time()
    rows, skipped = [], []
    for day in DAYS:
        row, err = run_day(day)
        if row is None:
            skipped.append((day, err))
            print(f'SPX {day}: SKIPPED ({err})', flush=True)
        else:
            rows.append(row)
            print(f"SPX {day}: entered @ {row['entry_time']} ({row['entry_reason']}), "
                  f"net_credit={row['net_credit']:.2f} pnl=${row['pnl_dollar']:+.0f} ({row['exit_reason']})", flush=True)

    with open('ic_owl_extend_spx_gex.json', 'w') as f:
        json.dump({'rows': rows, 'skipped': skipped}, f, indent=2, allow_nan=False)

    n = len(rows)
    if n:
        wins = sum(1 for r in rows if r['pnl_dollar'] > 0)
        total = sum(r['pnl_dollar'] for r in rows)
        worst = min(r['pnl_dollar'] for r in rows)
        print(f"\nSPX (gex-gated): n={n} win={wins/n*100:.1f}% sum$={total:+.0f} worst=${worst:.0f} "
              f"(skipped {len(skipped)} of {len(DAYS)} days)")
    print('elapsed', time.time() - t0)
