"""
Weekly SPX iron condor: sell every Monday, strikes at spot +/- 2 sigma (VIX as
IV proxy, flat-vol, same caveat as credit_spread/backtest.py -- no real
per-strike surface available), expiring that same week's Friday. Two widths
tested separately: 50pt and 20pt on both the call and put spread.

Data: OWL only (local sqlite is PURE 0DTE -- confirmed 0 rows where contract
expiry != trading day, so it cannot hold a multi-day position at all).
Entry price = Monday's last/close print for each leg. Exit price = Friday's
last/close print, or $0.00 (expired worthless) if OWL has no print that day
(normal for a deep OTM leg that stopped trading). Same "last-trade, no NBBO"
caveat as the rest of this project -- real fills would run worse.

Sigma convention: sigma_price = spot * (VIX/100) * sqrt(5/365) -- VIX is an
annualized 30-day IV figure being used as a flat weekly-vol proxy; 5 calendar
days Monday->Friday. This is an approximation, not a real term-structure IV.
"""
import sys, time
sys.path.insert(0, 'live')
import trade_fade as tf
import datetime as dt
import pandas as pd
import json

def deep_history(symbol, start, end, chunk_days=300):
    all_bars = []
    cur = start
    while cur < end:
        nxt = min(cur + dt.timedelta(days=chunk_days), end)
        d = tf.owl_get_bars(symbol, period='1d', limit=500, from_=str(cur), to=str(nxt))
        all_bars.extend(d.get('bars', []))
        cur = nxt + dt.timedelta(days=1)
    return all_bars

def to_series(bars):
    out = {}
    for b in bars:
        d = dt.datetime.utcfromtimestamp(b['t']/1000).date()
        out[d] = b['c']
    return out

START = dt.date(2022, 1, 1)
END = dt.date(2026, 10, 24)

print("Fetching SPX and VIX daily history...")
spx_series = to_series(deep_history('SPX', START, END))
vix_series = to_series(deep_history('VIX', START, END))
print(f"  SPX days: {len(spx_series)}  VIX days: {len(vix_series)}")

def nearest_strike_round5(x):
    return round(x/5)*5

def fetch_price(occ, day, cache, retries=2):
    key = (occ, day)
    if key in cache: return cache[key]
    for attempt in range(retries):
        try:
            d = tf.owl_get_bars(occ, period='1d', limit=3, from_=str(day), to=str(day))
            bars = d.get('bars', [])
            for b in bars:
                bd = dt.datetime.utcfromtimestamp(b['t']/1000).date()
                if bd == day:
                    cache[key] = b['c']
                    return b['c']
            cache[key] = None
            return None
        except Exception as e:
            time.sleep(1)
    cache[key] = None
    return None

cache = {}
all_mondays = [d for d in sorted(spx_series) if d.weekday() == 0 and d >= START]

results = {50: [], 20: []}
skipped = {'no_spot_or_vix':0, 'no_friday_data':0, 'no_entry_price':0}

for i, monday in enumerate(all_mondays):
    friday = monday + dt.timedelta(days=4)
    spot = spx_series.get(monday)
    vix = vix_series.get(monday)
    if spot is None or vix is None:
        skipped['no_spot_or_vix'] += 1
        continue
    if friday not in spx_series:
        skipped['no_friday_data'] += 1
        continue

    sigma = spot * (vix/100.0) * (5/365)**0.5
    short_call_k = nearest_strike_round5(spot + sigma)
    short_put_k = nearest_strike_round5(spot - sigma)
    fri_compact = friday.strftime('%y%m%d')

    def occ(right, strike):
        return f'O:SPXW{fri_compact}{right}{int(round(strike*1000)):08d}'

    sc_entry = fetch_price(occ('C', short_call_k), monday, cache)
    sp_entry = fetch_price(occ('P', short_put_k), monday, cache)
    if sc_entry is None or sp_entry is None:
        skipped['no_entry_price'] += 1
        continue

    for width in (50, 20):
        long_call_k = short_call_k + width
        long_put_k = short_put_k - width
        lc_entry = fetch_price(occ('C', long_call_k), monday, cache)
        lp_entry = fetch_price(occ('P', long_put_k), monday, cache)
        if lc_entry is None or lp_entry is None:
            continue
        net_credit = (sc_entry - lc_entry) + (sp_entry - lp_entry)
        if net_credit <= 0:
            continue

        sc_exit = fetch_price(occ('C', short_call_k), friday, cache) or 0.0
        lc_exit = fetch_price(occ('C', long_call_k), friday, cache) or 0.0
        sp_exit = fetch_price(occ('P', short_put_k), friday, cache) or 0.0
        lp_exit = fetch_price(occ('P', long_put_k), friday, cache) or 0.0
        cost_to_close = (sc_exit - lc_exit) + (sp_exit - lp_exit)

        pnl_pct = (net_credit - cost_to_close) / net_credit
        pnl_dollar = (net_credit - cost_to_close) * 100
        results[width].append({
            'monday': str(monday), 'friday': str(friday), 'spot': spot, 'vix': vix, 'sigma': sigma,
            'short_call_k': short_call_k, 'long_call_k': long_call_k,
            'short_put_k': short_put_k, 'long_put_k': long_put_k,
            'net_credit': net_credit, 'cost_to_close': cost_to_close,
            'pnl_pct': pnl_pct, 'pnl_dollar': pnl_dollar,
        })
    if i % 20 == 0:
        print(f"  ...{i}/{len(all_mondays)} Mondays processed")

print("\nSkipped:", skipped)
for width, recs in results.items():
    df = pd.DataFrame(recs)
    df.to_csv(f'weekly_ic/trades_width{width}.csv', index=False)
    n = len(df)
    if n == 0:
        print(f"width={width}: NO TRADES")
        continue
    win = (df.pnl_dollar>0).mean()*100
    print(f"width={width}: n={n} win={win:.1f}% sum=${df.pnl_dollar.sum():+.0f} avg=${df.pnl_dollar.mean():+.0f} worst=${df.pnl_dollar.min():.0f} best=${df.pnl_dollar.max():.0f}")
