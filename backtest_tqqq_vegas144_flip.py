"""
TQQQ "always-in-market" EMA144 flip strategy -- stock/margin, not options.

Modeled on a reference report the user shared (an external tool, "OWL220a"):
price vs EMA144 on 30-minute bars, always long or short (never flat), flip
immediately whenever the 30-min close crosses EMA144. This replaces the
discrete "breakout the tunnel, buy an ATM 0DTE option, +20% target /
reversal stop / EOD flatten" approach of backtest_tqqq_vegas30_buy.py with
a much simpler, always-committed directional system traded on the
underlying itself.

Mechanics:
  - Continuous 30-min RTH close series across every weekday (not just
    Fridays -- this strategy can hold positions for days/weeks), same
    resampling as backtest_tqqq_vegas30_buy.py (last 1-min close observed
    in each 30-min window, 09:30-15:30, 13 bars/day).
  - EMA144 (alpha = 2/145) computed continuously from the first bar;
    the first WARMUP_BARS (144, ~11 trading days) are not traded.
  - At the first warmed-up bar, open a position in the direction of that
    bar's regime (close > EMA144 -> long, else short). From then on,
    whenever a bar's close crosses to the other side of EMA144, close the
    old position and open the opposite one, both at that bar's close
    (a "flip" -- always in the market, no flat period).
  - Position size: a fixed $10,000 notional per trade, no compounding
    (shares = notional / entry_price; same formula whether long or
    short -- "full cash", no leverage multiplier, per the reference's
    "正股可以融资, 这里按全额现金算" note).
  - A bar's mark-to-market P&L uses the position held ENTERING that bar
    (i.e. decided at the previous bar), so a flip bar's own P&L still
    reflects the pre-flip position -- no lookahead. This builds a
    30-min equity curve that compounds down to a daily one for
    Sharpe/Sortino/drawdown/win-day stats.
  - A mirror "reverse control" series (flip to the opposite side every
    time) is computed from the exact same flip points, to show whether
    the real system has genuine directional edge over just capturing
    SOXL's realized volatility in either direction.
  - Stats are split the same way as the reference: before vs. the most
    recent 1 year (anchored on today, 2026-11-28), and the 2-year total.

New file only. Run: python3 backtest_tqqq_vegas144_flip.py
"""
import json
import time
import urllib.request
import urllib.parse
import csv
import math
import logging
import sys
from pathlib import Path
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

SYMBOL = 'TQQQ'
TRADES_CSV = Path('trades_tqqq_vegas144_flip.csv')
DAILY_CSV = Path('daily_tqqq_vegas144_flip.csv')
SPOT_CACHE_DIR = Path('/tmp/tqqq_spot_cache')
TOKEN_FILE = Path('live/owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
START = '2024-10-18'
END = '2026-11-27'
TODAY = date(2026, 11, 28)
EMA_LEN = 144
WARMUP_BARS = EMA_LEN
NOTIONAL = 10_000.0
NY = ZoneInfo('America/New_York')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(message)s',
    handlers=[logging.FileHandler('backtest_tqqq_vegas144_flip.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('tqqqflip144')


def owl_get_bars(symbol_or_occ, day, retries=5):
    token = TOKEN_FILE.read_text().strip()
    tomorrow = (datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1)).isoformat()
    params = {'symbol': symbol_or_occ, 'period': '1m', 'from': day, 'to': tomorrow, 'limit': 5000}
    url = f'{BASE}/api/v1/user/bars?' + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read()).get('bars', [])
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'owl_get_bars failed for {symbol_or_occ} {day}: {last}')


def closes_on_day(bars, day):
    rows = []
    for b in bars:
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.strftime('%Y-%m-%d') != day:
            continue
        rows.append((d.strftime('%H:%M'), b['c']))
    rows.sort(key=lambda r: r[0])
    return rows


def cached_spot_raw(day):
    SPOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    f = SPOT_CACHE_DIR / f'{SYMBOL}_{day}.json'
    if f.exists():
        return json.loads(f.read_text())
    bars = owl_get_bars(SYMBOL, day)
    f.write_text(json.dumps(bars))
    return bars


def _mins(hhmm):
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def all_weekdays(start, end):
    cur = datetime.strptime(start, '%Y-%m-%d').date()
    endd = datetime.strptime(end, '%Y-%m-%d').date()
    out = []
    while cur < endd:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


RTH_LABELS = [f'{(570 + 30 * i) // 60:02d}:{(570 + 30 * i) % 60:02d}' for i in range(13)]  # 09:30 .. 15:30


def resample_30m(close_rows):
    buckets = {}
    for hhmm, c in close_rows:
        if hhmm < '09:30' or hhmm >= '16:00':
            continue
        idx = (_mins(hhmm) - 570) // 30
        if idx < 0 or idx >= 13:
            continue
        buckets[RTH_LABELS[idx]] = c
    return [(lbl, buckets[lbl]) for lbl in RTH_LABELS if lbl in buckets]


def build_continuous_series():
    weekdays = all_weekdays(START, END)
    combined = []
    n_fail = 0
    for day in weekdays:
        try:
            raw = cached_spot_raw(day)
        except Exception as e:
            log.warning(f'{day}: spot fetch failed, dropped: {e}')
            n_fail += 1
            continue
        for lbl, c in resample_30m(closes_on_day(raw, day)):
            combined.append((day, lbl, c))
    log.info(f'{len(weekdays)} weekdays -> {len(combined)} 30m bars ({n_fail} days dropped on fetch failure).')
    return combined


def run_flip(combined, reverse=False):
    """Returns (trades, bar_equity) where bar_equity is a list of
    (day, label, close, cum_pnl) aligned 1:1 with `combined`."""
    alpha = 2.0 / (EMA_LEN + 1)
    ema = combined[0][2]
    position = 0.0       # signed shares, 0 = flat (only true before warmup)
    entry_price = None
    entry_idx = None
    cum_pnl = 0.0
    trades = []
    bar_equity = []
    prev_close = None

    for i, (day, lbl, c) in enumerate(combined):
        if i == 0:
            ema = c
        else:
            ema = alpha * c + (1 - alpha) * ema
            # mark-to-market the position held ENTERING this bar
            cum_pnl += position * (c - prev_close)
        bar_equity.append((day, lbl, c, cum_pnl))

        if i >= WARMUP_BARS:
            want_long = c > ema
            if reverse:
                want_long = not want_long
            want_sign = 1.0 if want_long else -1.0
            cur_sign = 0.0 if position == 0 else (1.0 if position > 0 else -1.0)
            if cur_sign != want_sign:
                if position != 0:
                    pnl = position * (c - entry_price)
                    trades.append({
                        'side': 'long' if position > 0 else 'short',
                        'entry_day': entry_idx[0], 'entry_time': entry_idx[1], 'entry_price': entry_price,
                        'exit_day': day, 'exit_time': lbl, 'exit_price': c, 'pnl_dollar': pnl,
                    })
                shares = NOTIONAL / c
                position = shares * want_sign
                entry_price = c
                entry_idx = (day, lbl)
        prev_close = c

    # close the final open position at the last bar (mark as still-open in the ledger)
    if position != 0:
        last_day, last_lbl, last_c, _ = bar_equity[-1]
        pnl = position * (last_c - entry_price)
        trades.append({
            'side': 'long' if position > 0 else 'short',
            'entry_day': entry_idx[0], 'entry_time': entry_idx[1], 'entry_price': entry_price,
            'exit_day': last_day, 'exit_time': last_lbl, 'exit_price': last_c, 'pnl_dollar': pnl,
            'still_open': True,
        })

    return trades, bar_equity


def daily_series(bar_equity):
    """Collapse bar-level cum_pnl to one value per day (last bar of day)."""
    out = {}
    for day, lbl, c, cum in bar_equity:
        out[day] = cum
    days = sorted(out)
    return days, [out[d] for d in days]


def compute_stats(trades, days, equity, label):
    pnls = [t['pnl_dollar'] for t in trades]
    n = len(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]

    daily_pnl = [equity[i] - (equity[i - 1] if i > 0 else 0.0) for i in range(len(equity))]
    mean_d = sum(daily_pnl) / len(daily_pnl) if daily_pnl else 0.0
    var_d = sum((x - mean_d) ** 2 for x in daily_pnl) / (len(daily_pnl) - 1) if len(daily_pnl) > 1 else 0.0
    std_d = math.sqrt(var_d)
    downside = [x for x in daily_pnl if x < 0]
    down_var = sum(x ** 2 for x in downside) / len(downside) if downside else 0.0
    down_std = math.sqrt(down_var)
    sharpe = (mean_d / std_d * math.sqrt(252)) if std_d > 0 else None
    sortino = (mean_d / down_std * math.sqrt(252)) if down_std > 0 else None
    se = std_d / math.sqrt(len(daily_pnl)) if len(daily_pnl) > 1 else 0.0
    t_stat = mean_d / se if se > 0 else None

    peak, maxdd = 0.0, 0.0
    for v in equity:
        peak = max(peak, v)
        maxdd = min(maxdd, v - peak)

    win_days = sum(1 for x in daily_pnl if x > 0)
    streak = cur_streak = 0
    for x in daily_pnl:
        if x <= 0:
            cur_streak += 1
            streak = max(streak, cur_streak)
        else:
            cur_streak = 0

    best_i = max(range(len(daily_pnl)), key=lambda i: daily_pnl[i]) if daily_pnl else None
    worst_i = min(range(len(daily_pnl)), key=lambda i: daily_pnl[i]) if daily_pnl else None

    total_pnl = equity[-1] if equity else 0.0
    capital = NOTIONAL + abs(maxdd)
    n_trading_days = len(days)
    annualized = (total_pnl / capital * 252 / n_trading_days) if capital and n_trading_days else None

    return dict(
        label=label, n=n, total_pnl=round(total_pnl, 2),
        win_rate=round(len(wins) / n * 100, 1) if n else None,
        avg_win=round(sum(wins) / len(wins), 2) if wins else 0.0,
        avg_loss=round(sum(losses) / len(losses), 2) if losses else 0.0,
        profit_factor=round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        profit_ratio=round((sum(wins) / len(wins)) / abs(sum(losses) / len(losses)), 2) if wins and losses and sum(losses) < 0 else None,
        avg_trade=round(total_pnl / n, 2) if n else None,
        max_drawdown=round(maxdd, 2), capital=round(capital, 2),
        annualized_pct=round(annualized * 100, 1) if annualized is not None else None,
        sharpe=round(sharpe, 2) if sharpe is not None else None,
        sortino=round(sortino, 2) if sortino is not None else None,
        t_stat=round(t_stat, 2) if t_stat is not None else None,
        win_days_pct=round(win_days / len(daily_pnl) * 100, 1) if daily_pnl else None,
        max_losing_streak=streak,
        best_day=round(daily_pnl[best_i], 2) if best_i is not None else None,
        best_day_date=days[best_i] if best_i is not None else None,
        worst_day=round(daily_pnl[worst_i], 2) if worst_i is not None else None,
        worst_day_date=days[worst_i] if worst_i is not None else None,
        n_trading_days=n_trading_days,
    )


def slice_period(trades, days, equity, start_day, end_day):
    """Re-baseline equity to 0 at the start of the slice (so drawdown /
    annualized are period-local, matching the reference's per-period rows)."""
    idxs = [i for i, d in enumerate(days) if start_day <= d < end_day]
    if not idxs:
        return [], [], []
    base = equity[idxs[0] - 1] if idxs[0] > 0 else 0.0
    sub_days = [days[i] for i in idxs]
    sub_equity = [equity[i] - base for i in idxs]
    sub_trades = [t for t in trades if start_day <= t['exit_day'] < end_day]
    return sub_trades, sub_days, sub_equity


def main():
    combined = build_continuous_series()
    trades, bar_equity = run_flip(combined, reverse=False)
    rtrades, rbar_equity = run_flip(combined, reverse=True)
    days, equity = daily_series(bar_equity)
    _, requity = daily_series(rbar_equity)

    with open(TRADES_CSV, 'w', newline='') as f:
        fieldnames = ['side', 'entry_day', 'entry_time', 'entry_price', 'exit_day', 'exit_time',
                      'exit_price', 'pnl_dollar', 'still_open']
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
        w.writeheader()
        w.writerows(trades)

    with open(DAILY_CSV, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['day', 'cum_pnl', 'reverse_cum_pnl'])
        for d, e, re in zip(days, equity, requity):
            w.writerow([d, round(e, 2), round(re, 2)])

    one_year_ago = (TODAY - timedelta(days=365)).isoformat()
    t_before, d_before, e_before = slice_period(trades, days, equity, START, one_year_ago)
    t_recent, d_recent, e_recent = slice_period(trades, days, equity, one_year_ago, END)
    rt_all = rtrades
    stats_before = compute_stats(t_before, d_before, e_before, f'< {one_year_ago}') if d_before else None
    stats_recent = compute_stats(t_recent, d_recent, e_recent, f'>= {one_year_ago}') if d_recent else None
    stats_total = compute_stats(trades, days, equity, 'total')
    stats_reverse = compute_stats(rt_all, days, requity, 'reverse control')

    json.dump({
        'before': stats_before, 'recent': stats_recent, 'total': stats_total, 'reverse': stats_reverse,
        'one_year_ago': one_year_ago,
    }, open('vegas144_flip_tqqq_data.json', 'w'), indent=1)

    for s in (stats_before, stats_recent, stats_total, stats_reverse):
        if s:
            log.info(f"{s['label']}: n={s['n']} total=${s['total_pnl']:+,.0f} wr={s['win_rate']}% "
                      f"pf={s['profit_factor']} maxdd=${s['max_drawdown']:+,.0f} ann={s['annualized_pct']}% "
                      f"sharpe={s['sharpe']} sortino={s['sortino']}")


if __name__ == '__main__':
    main()
