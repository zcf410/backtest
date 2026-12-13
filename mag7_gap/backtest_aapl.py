"""
Mag7 earnings-gap debit-spread backtest -- AAPL only (validation pass).

Strategy: after AAPL reports earnings (always AMC for AAPL), measure the
overnight gap (close on earnings day -> open on the next trading day). If
the gap exceeds GAP_THRESHOLD, enter a debit call spread (gap up) or debit
put spread (gap down) at that next-day open, sized by the pre-earnings
expected move (ATM straddle price), expiring the Friday one week after the
immediate post-earnings Friday (AAPL earnings are always Thursday AMC, so
the immediate Friday is 0DTE from the gap -- a first pass at 0DTE-and-hold
found all 5 qualifying events expired worthless because of same-day
intraday reversals after the gap; this version gives the move a full
week to play out instead). Hold to that expiration; P&L from underlying
close on expiry (intrinsic value), vs. the entry debit.

Data source: OWL (bars for underlying + per-contract OCC option bars).
No fabricated data -- every price below is a real historical quote pulled
from OWL. events where OWL has no data are skipped and reported as such.
"""
import requests
import datetime
import json

TOKEN = open('/Users/xudongwu/proj/backtest/live/owl_token.txt').read().strip()
BASE = 'https://owl-336052484516.us-central1.run.app'
HDR = {'Authorization': f'Bearer {TOKEN}'}

GAP_THRESHOLD = 0.03  # +/-3%
STRIKE_STEP = 5.0     # AAPL strike increment used for rounding (actual chain may be finer; existence is verified per-contract)

# AAPL earnings dates, all after-market-close (AMC). Source: SEC 8-K filings / earnings press releases via web search.
# NOTE: 2026-11-02 was dropped -- it fell on a Monday, breaking AAPL's consistent Thursday-AMC pattern, so it
# could not be corroborated and is treated as unreliable rather than guessed.
EARNINGS_DATES = [
    ('FY2023 Q3', '2023-08-03'),
    ('FY2023 Q4', '2023-11-02'),
    ('FY2024 Q1', '2024-02-01'),
    ('FY2024 Q2', '2024-05-02'),
    ('FY2024 Q3', '2024-08-01'),
    ('FY2024 Q4', '2024-10-31'),
    ('FY2025 Q1', '2025-01-30'),
    ('FY2025 Q2', '2025-05-01'),
    ('FY2025 Q3', '2025-07-31'),
    ('FY2025 Q4', '2025-10-30'),
    ('FY2026 Q1', '2026-01-29'),
    ('FY2026 Q2', '2026-04-30'),
    ('FY2026 Q3', '2026-07-30'),
]


def get_bars(symbol, frm, to, limit=30):
    r = requests.get(f'{BASE}/api/v1/user/bars',
                      params={'symbol': symbol, 'period': '1d', 'from': frm, 'to': to, 'limit': limit},
                      headers=HDR, timeout=40)
    r.raise_for_status()
    d = r.json()
    bars = []
    for b in d.get('bars', []):
        t = datetime.datetime.utcfromtimestamp(b['t'] / 1000).date()
        bars.append({'date': t, 'o': b['o'], 'c': b['c'], 'h': b.get('h'), 'l': b.get('l')})
    # de-dup same-day double bars (seen in underlying feed), keep last
    by_date = {}
    for b in bars:
        by_date[b['date']] = b
    return sorted(by_date.values(), key=lambda b: b['date'])


def occ_symbol(underlying, expiry_date, right, strike):
    yy = expiry_date.strftime('%y%m%d')
    cp = 'C' if right == 'call' else 'P'
    strike_code = f'{int(round(strike * 1000)):08d}'
    return f'O:{underlying}{yy}{cp}{strike_code}'


def nearest_friday_on_or_after(d):
    days_ahead = (4 - d.weekday()) % 7  # Friday = weekday 4
    return d + datetime.timedelta(days=days_ahead)


def round_to_step(x, step):
    return round(x / step) * step


def main():
    results = []
    for label, d_str in EARNINGS_DATES:
        earn_date = datetime.date(*map(int, d_str.split('-')))
        window_from = (earn_date - datetime.timedelta(days=10)).isoformat()
        window_to = (earn_date + datetime.timedelta(days=10)).isoformat()

        try:
            bars = get_bars('AAPL', window_from, window_to)
        except Exception as e:
            results.append({'label': label, 'earnings_date': d_str, 'status': f'underlying bars failed: {e}'})
            continue

        on_or_before = [b for b in bars if b['date'] <= earn_date]
        after = [b for b in bars if b['date'] > earn_date]
        if not on_or_before or not after:
            results.append({'label': label, 'earnings_date': d_str, 'status': 'insufficient underlying bar coverage'})
            continue

        earn_bar = on_or_before[-1]
        if earn_bar['date'] != earn_date:
            results.append({'label': label, 'earnings_date': d_str, 'status': f"no bar exactly on earnings date (nearest {earn_bar['date']})"})
            continue

        gap_bar = after[0]
        gap_day = gap_bar['date']
        prior_close = earn_bar['c']
        gap_open = gap_bar['o']
        gap_pct = (gap_open - prior_close) / prior_close

        rec = {
            'label': label, 'earnings_date': d_str, 'gap_day': gap_day.isoformat(),
            'prior_close': prior_close, 'gap_open': gap_open, 'gap_pct': round(gap_pct * 100, 2),
        }

        if abs(gap_pct) < GAP_THRESHOLD:
            rec['status'] = 'no trade (gap below threshold)'
            results.append(rec)
            continue

        direction = 'up' if gap_pct > 0 else 'down'
        rec['direction'] = direction

        expiry = nearest_friday_on_or_after(earn_date) + datetime.timedelta(days=7)
        rec['expiry'] = expiry.isoformat()

        # --- expected move via ATM straddle, priced at close on earnings day (pre-announcement) ---
        atm_strike = round_to_step(prior_close, STRIKE_STEP)
        call_occ = occ_symbol('AAPL', expiry, 'call', atm_strike)
        put_occ = occ_symbol('AAPL', expiry, 'put', atm_strike)
        try:
            call_bars = get_bars(call_occ, window_from, window_to)
            put_bars = get_bars(put_occ, window_from, window_to)
        except Exception as e:
            rec['status'] = f'ATM straddle bars failed: {e}'
            results.append(rec)
            continue

        call_on_earn = [b for b in call_bars if b['date'] == earn_date]
        put_on_earn = [b for b in put_bars if b['date'] == earn_date]
        if not call_on_earn or not put_on_earn:
            rec['status'] = f'no ATM straddle quote on earnings date for strike {atm_strike} (expiry {expiry})'
            results.append(rec)
            continue

        em_dollars = call_on_earn[0]['c'] + put_on_earn[0]['c']
        width = max(STRIKE_STEP, round_to_step(em_dollars, STRIKE_STEP))
        rec['atm_strike'] = atm_strike
        rec['expected_move'] = round(em_dollars, 2)
        rec['width'] = width

        # --- construct the debit spread at gap-day open ---
        base_strike = round_to_step(gap_open, STRIKE_STEP)
        if direction == 'up':
            buy_strike, sell_strike, right = base_strike, base_strike + width, 'call'
        else:
            buy_strike, sell_strike, right = base_strike, base_strike - width, 'put'
        rec['buy_strike'] = buy_strike
        rec['sell_strike'] = sell_strike

        buy_occ = occ_symbol('AAPL', expiry, right, buy_strike)
        sell_occ = occ_symbol('AAPL', expiry, right, sell_strike)
        try:
            buy_bars = get_bars(buy_occ, window_from, window_to)
            sell_bars = get_bars(sell_occ, window_from, window_to)
        except Exception as e:
            rec['status'] = f'spread leg bars failed: {e}'
            results.append(rec)
            continue

        buy_on_gap = [b for b in buy_bars if b['date'] == gap_day]
        sell_on_gap = [b for b in sell_bars if b['date'] == gap_day]
        if not buy_on_gap or not sell_on_gap:
            rec['status'] = f'no leg quote on gap day for {buy_occ}/{sell_occ}'
            results.append(rec)
            continue

        debit = buy_on_gap[0]['o'] - sell_on_gap[0]['o']
        rec['debit'] = round(debit, 2)

        # --- payoff at expiration: intrinsic value from underlying close on expiry date ---
        exp_bars = [b for b in bars if b['date'] == expiry]
        if not exp_bars:
            # expiry may be beyond our fetch window (shouldn't happen since expiry == gap_day in all AAPL cases)
            try:
                exp_bars = get_bars('AAPL', expiry.isoformat(), (expiry + datetime.timedelta(days=3)).isoformat())
                exp_bars = [b for b in exp_bars if b['date'] == expiry]
            except Exception:
                exp_bars = []
        if not exp_bars:
            rec['status'] = f'no underlying bar on expiry date {expiry}'
            results.append(rec)
            continue

        settle = exp_bars[0]['c']
        if right == 'call':
            buy_val = max(0.0, settle - buy_strike)
            sell_val = max(0.0, settle - sell_strike)
        else:
            buy_val = max(0.0, buy_strike - settle)
            sell_val = max(0.0, sell_strike - settle)
        payoff = buy_val - sell_val
        pnl_per_spread = (payoff - debit) * 100

        rec['settle_price'] = settle
        rec['payoff'] = round(payoff, 2)
        rec['pnl_dollar'] = round(pnl_per_spread, 2)
        rec['status'] = 'traded'
        results.append(rec)

    return results


if __name__ == '__main__':
    results = main()
    print(json.dumps(results, indent=2, default=str))

    traded = [r for r in results if r.get('status') == 'traded']
    print(f"\n{len(traded)} / {len(results)} events traded (gap >= {GAP_THRESHOLD*100:.0f}%)")
    if traded:
        total = sum(r['pnl_dollar'] for r in traded)
        wins = sum(1 for r in traded if r['pnl_dollar'] > 0)
        print(f"Total P&L: ${total:,.2f}   Win rate: {wins}/{len(traded)}")
