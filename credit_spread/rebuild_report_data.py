import json
import datetime as dt
import numpy as np
import pandas as pd

ACCOUNT = 100_000.0
SYMBOLS = ['SPY', 'QQQ', 'SPX']

df = pd.read_csv('credit_spread_trades_all.csv', parse_dates=['entry_date', 'exit_date'])


def max_drawdown_from_series(cum_vals):
    peak = 0.0
    maxdd = 0.0
    for v in cum_vals:
        if v > peak:
            peak = v
        dd = v - peak
        if dd < maxdd:
            maxdd = dd
    return maxdd


def build_cum_series(d):
    daily = d.groupby(d['exit_date'].dt.date)['pnl_total'].sum().sort_index()
    cum = 0.0
    out = []
    for day, v in daily.items():
        cum += v
        out.append({'day': str(day), 'cum_dollar': round(cum, 2), 'cum_pct': round(cum / ACCOUNT * 100, 4)})
    return out


def summary_for(d):
    n = len(d)
    wins = d[d.pnl_total > 0]
    losses = d[d.pnl_total <= 0]
    n_win, n_loss = len(wins), len(losses)
    sum_win = wins.pnl_total.sum()
    sum_loss = losses.pnl_total.sum()
    profit_factor = (sum_win / abs(sum_loss)) if sum_loss != 0 else float('inf')
    sum_pnl = d.pnl_total.sum()
    date_start = d.entry_date.min().date()
    date_end = d.exit_date.max().date()
    years = (date_end - date_start).days / 365.25

    cum_series = build_cum_series(d)
    cum_vals = [c['cum_dollar'] for c in cum_series]
    max_dd_dollar = abs(max_drawdown_from_series(cum_vals)) if cum_vals else 0.0
    max_dd_pct = max_dd_dollar / ACCOUNT * 100

    sum_pnl_pct = sum_pnl / ACCOUNT * 100
    annualized_pct = sum_pnl_pct / years if years > 0 else 0.0
    annualized_dollar = annualized_pct / 100 * ACCOUNT
    calmar_ratio = (annualized_pct / max_dd_pct) if max_dd_pct else float('inf')
    capital_3dd_dollar = 3 * max_dd_dollar
    annualized_pct_on_3dd = (annualized_dollar / capital_3dd_dollar * 100) if capital_3dd_dollar else float('inf')

    margin_deployed = (d.width - d.entry_credit) * 100 * d.contracts
    avg_margin_deployed_dollar = margin_deployed.mean()
    annualized_pct_on_margin = (annualized_dollar / avg_margin_deployed_dollar * 100) if avg_margin_deployed_dollar else float('inf')

    return {
        'n': n,
        'win_rate': n_win / n if n else 0.0,
        'avg_win_dollar': wins.pnl_total.mean() if n_win else 0.0,
        'avg_loss_dollar': losses.pnl_total.mean() if n_loss else 0.0,
        'sum_win_dollar': round(sum_win, 2),
        'sum_loss_dollar': round(sum_loss, 2),
        'n_win': n_win,
        'n_loss': n_loss,
        'profit_factor': profit_factor,
        'sum_pnl_dollar': round(sum_pnl, 2),
        'sum_pnl_pct': round(sum_pnl_pct, 4),
        'avg_pnl_dollar': d.pnl_total.mean(),
        'worst_pnl_dollar': round(d.pnl_total.min(), 2),
        'best_pnl_dollar': round(d.pnl_total.max(), 2),
        'avg_hold': d.dte_held.mean(),
        'avg_contracts': d.contracts.mean(),
        'avg_ivp': d.ivp.mean(),
        'avg_vrp': d.vrp.mean(),
        'time_stop_n': int((d.exit_reason == 'time_stop').sum()),
        'profit_target_n': int((d.exit_reason == 'profit_target').sum()),
        'hedge_n': int(d.hedge_suggested.sum()),
        'date_start': str(date_start),
        'date_end': str(date_end),
        'annualized_pct': annualized_pct,
        'annualized_dollar': annualized_dollar,
        'max_dd_pct': max_dd_pct,
        'max_dd_dollar': max_dd_dollar,
        'calmar_ratio': calmar_ratio,
        'capital_3dd_dollar': capital_3dd_dollar,
        'annualized_pct_on_3dd': annualized_pct_on_3dd,
        'avg_margin_deployed_dollar': avg_margin_deployed_dollar,
        'annualized_pct_on_margin': annualized_pct_on_margin,
    }, cum_series


summaries = {}
cum_series_all = {}
for sym in SYMBOLS:
    d = df[df.symbol == sym].copy()
    s, cs = summary_for(d)
    summaries[sym] = s
    cum_series_all[sym] = cs

# hist: shared $500-wide bins spanning comfortably past all three symbols' combined range
all_pnl = df.pnl_total.values
lo = int(np.floor(all_pnl.min() / 500) * 500) - 500
hi = int(np.ceil(all_pnl.max() / 500) * 500) + 500
edges = list(range(lo, hi + 500, 500))
bins_labels = [str(e) for e in edges[:-1]]
counts = {}
for sym in SYMBOLS:
    d = df[df.symbol == sym]
    c, _ = np.histogram(d.pnl_total.values, bins=edges)
    counts[sym] = [int(x) for x in c]

hist = {'bins': bins_labels, 'counts': counts}

# ivp_tier_stats: per symbol per IVP tier
tiers = [('30-45', 30, 45), ('45-65', 45, 65), ('>65', 65, float('inf'))]
ivp_tier_stats = {}
for sym in SYMBOLS:
    d = df[df.symbol == sym]
    ivp_tier_stats[sym] = {}
    for label, lo_t, hi_t in tiers:
        td = d[(d.ivp >= lo_t) & (d.ivp < hi_t)]
        n = len(td)
        ivp_tier_stats[sym][label] = {
            'n': n,
            'win_rate': (td.pnl_total > 0).mean() if n else 0.0,
            'avg_pnl': td.pnl_total.mean() if n else 0.0,
            'sum_pnl': td.pnl_total.sum() if n else 0.0,
        }

trades_out = []
for _, r in df.sort_values(['entry_date', 'symbol']).iterrows():
    trades_out.append({
        'symbol': r.symbol, 'entry_date': str(r.entry_date.date()), 'exit_date': str(r.exit_date.date()),
        'expiry': str(r.expiry), 'ivp': r.ivp, 'ivp_mult': r.ivp_mult, 'spot_entry': r.spot_entry,
        'vix_entry': r.vix_entry, 'short_strike': r.short_strike, 'long_strike': r.long_strike,
        'width': r.width, 'entry_credit': r.entry_credit, 'exit_credit': r.exit_credit,
        'contracts': int(r.contracts), 'pnl_per_contract': r.pnl_per_contract, 'pnl_total': r.pnl_total,
        'exit_reason': r.exit_reason, 'hedge_suggested': bool(r.hedge_suggested), 'dte_held': int(r.dte_held),
    })

out = {
    'summaries': summaries,
    'cum_series': cum_series_all,
    'hist': hist,
    'ivp_tier_stats': ivp_tier_stats,
    'trades': trades_out,
}

json.dump(out, open('report_data.json', 'w'))
print('wrote report_data.json')
for sym in SYMBOLS:
    s = summaries[sym]
    print(f"{sym}: n={s['n']} win={s['win_rate']*100:.1f}% pf={s['profit_factor']:.2f} "
          f"sum_pnl=${s['sum_pnl_dollar']:.0f} max_dd=${s['max_dd_dollar']:.0f} "
          f"capital_3dd=${s['capital_3dd_dollar']:.0f} date {s['date_start']}..{s['date_end']}")
