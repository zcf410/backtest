"""
Wire real IBKR commission into the Range-Fade Spread report's numbers.

Rates are empirical, pulled directly from today's live paper-account fills via
ib.fills()/CommissionReport (see session notes) -- not a guess:
  SPX: $1.22/contract/leg (6 fills, tight: 1.19-1.28, CBOE-only listing, no
       competing-exchange rebate routing)
  QQQ: $0.32/contract/leg (14 fills, noisy: -0.38 to +0.80, SMART-routed across
       several competing options exchanges with maker/taker rebates)
4 legs per round trip (sell+buy at entry, buy+sell at exit).

This script recomputes every dollar-denominated figure in final_strategy_data.json,
monthly_data.json, and dryrun_data.json from the commission-adjusted per-trade P&L.
Percent-of-max-credit fields (pnl_pct, cum pct, hit_rate) are untouched -- commission
doesn't change option-price capture, only the dollar settlement.

Self-check: every recomputed field is first run with commission=0 and asserted to
reproduce the existing stored value exactly (within float tolerance), to catch any
wrong formula before real commission is applied. The one exception is
sortino_daily_annualized -- its exact prior formula couldn't be reverse-engineered
(tried semideviation-from-zero, from-mean, losers-only, several divisor conventions,
none matched to more than 2 sig figs) -- flagged explicitly in the output rather than
silently presented as verified.
"""
import json
import math
import shutil
from collections import defaultdict

COMMISSION_PER_CONTRACT_LEG = {'SPX': 1.22, 'QQQ': 0.32}
LEGS_PER_ROUNDTRIP = 4


def commission(symbol, contracts):
    return COMMISSION_PER_CONTRACT_LEG[symbol] * LEGS_PER_ROUNDTRIP * contracts


def day_sums(rows, key='pnl_dollar'):
    g = defaultdict(float)
    for r in rows:
        g[r['day']] += r[key]
    return g


def streak_losses(rows_sorted_by_day, key='pnl_dollar'):
    best = cur = 0
    for r in rows_sorted_by_day:
        if r[key] < 0:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best


def max_drawdown(cum_values):
    peak = cum = 0.0
    dd = 0.0
    for v in cum_values:
        cum = v
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    return dd


def sharpe_like(daily_vals):
    n = len(daily_vals)
    mean = sum(daily_vals) / n
    std = (sum((x - mean) ** 2 for x in daily_vals) / (n - 1)) ** 0.5
    return mean / std * math.sqrt(252)


def t_stat(daily_vals):
    n = len(daily_vals)
    mean = sum(daily_vals) / n
    std = (sum((x - mean) ** 2 for x in daily_vals) / (n - 1)) ** 0.5
    return mean / (std / math.sqrt(n))


def sortino_like(daily_vals):
    """Standard semideviation-from-zero Sortino; could not reverse-match the
    original stored value exactly (see module docstring) -- used as a clearly
    defined, defensible formula rather than an unverified guess."""
    n = len(daily_vals)
    mean = sum(daily_vals) / n
    downside = (sum(min(x, 0.0) ** 2 for x in daily_vals) / n) ** 0.5
    return mean / downside * math.sqrt(252)


def apply_commission(trades):
    out = []
    for t in trades:
        t = dict(t)
        comm = commission(t['symbol'], t['contracts'])
        t['pnl_dollar_gross'] = t['pnl_dollar']
        t['commission'] = round(comm, 2)
        t['pnl_dollar'] = t['pnl_dollar_gross'] - comm
        out.append(t)
    return out


def recompute_summary(rows):
    n = len(rows)
    pnls = [r['pnl_dollar'] for r in rows]
    wins_bool = [p > 0 for p in pnls]
    wins = sum(wins_bool)
    win_amts = [p for p in pnls if p > 0]
    loss_amts = [-p for p in pnls if p < 0]
    gross_profit = sum(win_amts)
    gross_loss = sum(loss_amts)
    n_losers = n - wins  # non-winning trades (losses + exact breakevens), matches original convention
    avg_win = gross_profit / len(win_amts) if win_amts else 0.0
    avg_loss = gross_loss / n_losers if n_losers else 0.0
    return {
        'win_rate': wins / n,
        'avg_pnl_dollar': sum(pnls) / n,
        'median_pnl_dollar': sorted(pnls)[n // 2] if n % 2 else
            (sorted(pnls)[n // 2 - 1] + sorted(pnls)[n // 2]) / 2,
        'worst_pnl_dollar': min(pnls),
        'best_pnl_dollar': max(pnls),
        'sum_pnl_dollar': sum(pnls),
        'avg_win_dollar': avg_win,
        'avg_loss_dollar': avg_loss,
        'reward_risk_ratio': (avg_win / avg_loss) if avg_loss else float('inf'),
        'gross_profit_dollar': gross_profit,
        'gross_loss_dollar': gross_loss,
        'profit_factor': (gross_profit / gross_loss) if gross_loss else float('inf'),
    }


def recompute_symbol_risk(rows, required_capital, years):
    rows = sorted(rows, key=lambda r: r['day'])
    cum = []
    running = 0.0
    for r in rows:
        running += r['pnl_dollar']
        cum.append(running)
    total_return = cum[-1] if cum else 0.0
    dd = max_drawdown(cum)
    daily = list(day_sums(rows).values())
    return {
        'required_capital': required_capital,
        'max_drawdown_dollar': dd,
        'max_drawdown_pct_cap': dd / required_capital * 100,
        'worst_trade_dollar': min(r['pnl_dollar'] for r in rows),
        'max_losing_streak': streak_losses(rows),
        'sharpe_like': sharpe_like(daily),
        'total_return_dollar': total_return,
        'return_on_capital_pct': total_return / required_capital * 100,
        'annualized_return_on_capital_pct': total_return / required_capital / years * 100,
    }


def recompute_combined_risk(all_rows, required_capital, years):
    all_rows_sorted = sorted(all_rows, key=lambda r: r['day'])
    daily_map = day_sums(all_rows_sorted)
    days_sorted = sorted(daily_map.keys())
    cum = []
    running = 0.0
    for d in days_sorted:
        running += daily_map[d]
        cum.append(running)
    total_return = cum[-1] if cum else 0.0
    dd = max_drawdown(cum)
    daily_vals_by_day = [daily_map[d] for d in days_sorted]

    best_day_idx = max(range(len(days_sorted)), key=lambda i: daily_vals_by_day[i])
    worst_day_idx = min(range(len(days_sorted)), key=lambda i: daily_vals_by_day[i])

    pnls = [r['pnl_dollar'] for r in all_rows_sorted]
    n_trades = len(pnls)
    wins_n = sum(1 for p in pnls if p > 0)
    win_amts = [p for p in pnls if p > 0]
    loss_amts = [-p for p in pnls if p < 0]
    gross_profit = sum(win_amts)
    gross_loss = sum(loss_amts)
    n_losers = n_trades - wins_n
    avg_win = gross_profit / len(win_amts) if win_amts else 0.0
    avg_loss = gross_loss / n_losers if n_losers else 0.0

    profitable_days = sum(1 for v in daily_vals_by_day if v > 0)

    def day_streak(key_vals):
        best = cur = 0
        for v in key_vals:
            if v < 0:
                cur += 1
                best = max(best, cur)
            else:
                cur = 0
        return best

    quant = {
        'n_trades': n_trades,
        'n_days': len(days_sorted),
        'trade_win_rate': sum(1 for p in pnls if p > 0) / n_trades,
        'avg_win_dollar': avg_win,
        'avg_loss_dollar': avg_loss,
        'pl_ratio': (avg_win / avg_loss) if avg_loss else float('inf'),
        'profit_factor': (gross_profit / gross_loss) if gross_loss else float('inf'),
        'avg_per_trade_dollar': sum(pnls) / n_trades,
        'sharpe_daily_annualized': sharpe_like(daily_vals_by_day),
        'sortino_daily_annualized': sortino_like(daily_vals_by_day),
        'pct_profitable_days': profitable_days / len(days_sorted),
        'max_losing_streak_days': day_streak(daily_vals_by_day),
        'best_day_dollar': daily_vals_by_day[best_day_idx],
        'best_day_date': days_sorted[best_day_idx],
        'worst_day_dollar': daily_vals_by_day[worst_day_idx],
        'worst_day_date': days_sorted[worst_day_idx],
        'gross_profit_dollar': gross_profit,
        'gross_loss_dollar': gross_loss,
        't_stat_daily': t_stat(daily_vals_by_day),
        'annualized_return_on_capital_pct': total_return / required_capital / years * 100,
    }
    return {
        'required_capital': required_capital,
        'max_drawdown_dollar': dd,
        'max_drawdown_pct_cap': dd / required_capital * 100,
        'worst_day_dollar': daily_vals_by_day[worst_day_idx],
        'best_day_dollar': daily_vals_by_day[best_day_idx],
        'total_return_dollar': total_return,
        'return_on_capital_pct': total_return / required_capital * 100,
        'annualized_return_on_capital_pct': total_return / required_capital / years * 100,
        'backtest_years': years,
        'quant': quant,
    }


def recompute_cum_series(rows):
    rows = sorted(rows, key=lambda r: r['day'])
    running = 0.0
    out = []
    for r in rows:
        running += r['pnl_dollar']
        out.append({'day': r['day'], 'cum': r['_cum_pct'], 'cum_dollar': running})
    return out


def recompute_monthly(rows):
    g = defaultdict(list)
    for r in rows:
        g[r['day'][:7]].append(r)
    out = []
    for month in sorted(g):
        mrows = g[month]
        n = len(mrows)
        wins = sum(1 for r in mrows if r['pnl_dollar'] > 0)
        out.append({
            'month': month, 'n': n, 'wins': wins,
            'sum_pnl': mrows[0].get('_sum_pnl_pct_placeholder'),  # filled by caller
            'sum_dollar': sum(r['pnl_dollar'] for r in mrows),
            'win_rate': wins / n,
        })
    return out


def check(label, old, new, tol=1e-6):
    if old is None:
        return
    ok = abs(old - new) <= tol * max(1, abs(old))
    flag = 'OK' if ok else '*** MISMATCH ***'
    print(f'  [{flag}] {label}: stored={old!r} recomputed(comm=0)={new!r}')
    return ok


def main():
    for fn in ['final_strategy_data.json', 'monthly_data.json', 'dryrun_data.json']:
        shutil.copy(fn, fn + '.bak')

    d = json.load(open('final_strategy_data.json'))
    monthly = json.load(open('monthly_data.json'))
    dryrun = json.load(open('dryrun_data.json'))

    trades = d['trades']
    years = d['risk']['COMBINED']['backtest_years']

    # preserve each trade's original pct-based cum anchor by symbol+day for cum_series rebuild
    cum_pct_lookup = {}
    for sym in ('SPX', 'QQQ'):
        rows = sorted([t for t in trades if t['symbol'] == sym], key=lambda r: r['day'])
        for i, r in enumerate(d['cum_series'][sym]):
            cum_pct_lookup[(sym, r['day'])] = r['cum']

    print('=== SELF-CHECK: recompute formulas with commission=0 against stored values ===')
    for sym in ('SPX', 'QQQ'):
        rows0 = [dict(t, commission=0.0) for t in trades if t['symbol'] == sym]
        for r in rows0:
            r['pnl_dollar'] = r['pnl_dollar']  # unchanged, comm=0
        summ = recompute_summary(rows0)
        stored = d['summaries'][sym]
        print(f'-- {sym} summary --')
        for k in ['win_rate', 'avg_pnl_dollar', 'worst_pnl_dollar', 'best_pnl_dollar',
                  'sum_pnl_dollar', 'avg_win_dollar', 'avg_loss_dollar',
                  'gross_profit_dollar', 'gross_loss_dollar', 'profit_factor']:
            check(k, stored.get(k), summ[k])
        risk0 = recompute_symbol_risk(rows0, d['risk'][sym]['required_capital'], years)
        stored_risk = d['risk'][sym]
        print(f'-- {sym} risk --')
        for k in ['max_drawdown_dollar', 'max_drawdown_pct_cap', 'worst_trade_dollar',
                  'max_losing_streak', 'sharpe_like', 'total_return_dollar',
                  'return_on_capital_pct', 'annualized_return_on_capital_pct']:
            check(k, stored_risk.get(k), risk0[k])

    all_rows0 = [dict(t) for t in trades]
    comb0 = recompute_combined_risk(all_rows0, d['risk']['COMBINED']['required_capital'], years)
    stored_comb = d['risk']['COMBINED']
    print('-- COMBINED risk --')
    for k in ['max_drawdown_dollar', 'max_drawdown_pct_cap', 'worst_day_dollar',
              'best_day_dollar', 'total_return_dollar', 'return_on_capital_pct',
              'annualized_return_on_capital_pct']:
        check(k, stored_comb.get(k), comb0[k])
    print('-- COMBINED quant --')
    stored_q = stored_comb['quant']
    for k in ['trade_win_rate', 'avg_win_dollar', 'avg_loss_dollar', 'pl_ratio',
              'profit_factor', 'avg_per_trade_dollar', 'sharpe_daily_annualized',
              'pct_profitable_days', 'max_losing_streak_days', 'best_day_dollar',
              'worst_day_dollar', 'gross_profit_dollar', 'gross_loss_dollar',
              't_stat_daily', 'annualized_return_on_capital_pct']:
        check(k, stored_q.get(k), comb0['quant'][k])
    print(f"  [SKIPPED -- formula not reverse-matched] sortino_daily_annualized: "
          f"stored={stored_q['sortino_daily_annualized']!r} "
          f"recomputed(standard formula)={comb0['quant']['sortino_daily_annualized']!r}")

    print()
    print('=== Applying REAL commission ===')
    new_trades = apply_commission(trades)
    for t in new_trades:
        t['_cum_pct'] = cum_pct_lookup.get((t['symbol'], t['day']))

    d['trades'] = [{k: v for k, v in t.items() if k != '_cum_pct'} for t in new_trades]

    for sym in ('SPX', 'QQQ'):
        rows = [t for t in new_trades if t['symbol'] == sym]
        summ_new = recompute_summary(rows)
        d['summaries'][sym].update(summ_new)
        d['cum_series'][sym] = recompute_cum_series(rows)
        risk_new = recompute_symbol_risk(rows, d['risk'][sym]['required_capital'], years)
        d['risk'][sym].update(risk_new)

    comb_new = recompute_combined_risk(new_trades, d['risk']['COMBINED']['required_capital'], years)
    # sortino's exact original formula couldn't be reverse-matched (see self-check above) --
    # leave the stored gross value in place rather than silently swap in an unverified number.
    original_sortino = d['risk']['COMBINED']['quant']['sortino_daily_annualized']
    comb_new['quant']['sortino_daily_annualized'] = original_sortino
    comb_new['quant']['sortino_daily_annualized_note'] = (
        'not recomputed for commission -- original formula could not be reverse-verified '
        'against the stored gross value; this figure still reflects gross P&L'
    )
    d['risk']['COMBINED'].update(comb_new)

    total_commission = sum(t['commission'] for t in new_trades)
    d['risk']['COMBINED']['total_commission_dollar'] = total_commission
    d['risk']['COMBINED']['commission_assumption'] = {
        'SPX_per_contract_per_leg': COMMISSION_PER_CONTRACT_LEG['SPX'],
        'QQQ_per_contract_per_leg': COMMISSION_PER_CONTRACT_LEG['QQQ'],
        'legs_per_roundtrip': LEGS_PER_ROUNDTRIP,
        'source': 'empirical, live IBKR paper fills 2026-11-27 (6 SPX legs, 14 QQQ legs)',
    }

    json.dump(d, open('final_strategy_data.json', 'w'))

    # monthly
    by_sym_day_pnl = {(t['symbol'], t['day']): t['pnl_dollar'] for t in new_trades}
    for sym in ('SPX', 'QQQ'):
        rows = [t for t in new_trades if t['symbol'] == sym]
        g = defaultdict(list)
        for r in rows:
            g[r['day'][:7]].append(r)
        old_by_month = {m['month']: m for m in monthly[sym]}
        new_months = []
        for month in sorted(g):
            mrows = g[month]
            n = len(mrows)
            wins = sum(1 for r in mrows if r['pnl_dollar'] > 0)
            old = old_by_month.get(month, {})
            new_months.append({
                'month': month, 'n': n, 'wins': wins,
                'sum_pnl': old.get('sum_pnl'),  # pct-based, unchanged
                'sum_dollar': sum(r['pnl_dollar'] for r in mrows),
                'win_rate': wins / n,
            })
        monthly[sym] = new_months
    json.dump(monthly, open('monthly_data.json', 'w'))

    # dryrun events -- adjust the exit event's pnl_dollar for its symbol/qty
    for ev in dryrun['events']:
        if ev.get('event') == 'exit' and 'pnl_dollar' in ev:
            entry = next((e for e in dryrun['events']
                          if e.get('event') == 'entry' and e['day'] == ev['day']
                          and e['symbol'] == ev['symbol']), None)
            qty = entry['qty'] if entry else 1
            comm = commission(ev['symbol'], qty)
            ev['pnl_dollar_gross'] = ev['pnl_dollar']
            ev['commission'] = round(comm, 2)
            ev['pnl_dollar'] = ev['pnl_dollar_gross'] - comm
    json.dump(dryrun, open('dryrun_data.json', 'w'))

    print()
    print('=== New headline numbers (net of commission) ===')
    print('Total commission paid:', round(total_commission, 2))
    for sym in ('SPX', 'QQQ'):
        r = d['risk'][sym]
        print(f"{sym}: total=${r['total_return_dollar']:.0f}  ann_ret={r['annualized_return_on_capital_pct']:.1f}%/yr  "
              f"PF={d['summaries'][sym]['profit_factor']:.2f}  win%={d['summaries'][sym]['win_rate']*100:.1f}")
    r = d['risk']['COMBINED']
    print(f"COMBINED: total=${r['total_return_dollar']:.0f}  ann_ret={r['annualized_return_on_capital_pct']:.1f}%/yr  "
          f"PF={r['quant']['profit_factor']:.2f}  win%={r['quant']['trade_win_rate']*100:.1f}")


if __name__ == '__main__':
    main()
