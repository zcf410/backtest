"""
Merge the OWL-sourced extension (2026-10-26 .. 2026-11-13) into the local-DB
backtest dataset (through 2026-10-23), recompute every derived stat, and
write updated JSON for ic_report.html's final-data and monthly-data blobs.

Inputs:
  - ic_final_strategy_data.json        local-DB trades (through 2026-10-23)
  - scratch/ic_owl_extend.json          QQQ fixed-10:00 rows (first pass)
  - scratch/qqq_retry_results2.json     QQQ rows recovered via 1m->5m fallback
  - scratch/ic_owl_extend_spx_gex.json  SPX GEX-gated rows (first pass)
  - scratch/spx_extra_retry.json        SPX rows recovered after the
                                         partial-checkpoint-data fix

2026-10-28 is excluded entirely for both symbols (confirmed genuine OWL
data gap, see conversation). QQQ 2026-11-05 is excluded (long put leg had
zero trades that day -- real illiquidity, not a data bug).

2026-11-19: the range-fallback entry rule (enter regardless of GEX if the
09:30-11:00 range hasn't broken out by 11:10) was reverted in trade_ic.py --
it let SPX enter with GEX reading negative at every morning checkpoint,
exactly what the filter exists to block. So the 3 SPX days that only
entered via that fallback (2026-10-30, 2026-11-05, 2026-11-13) are dropped
here too -- under the current (GEX-only, no bypass) rule those days would
have been skipped entirely, same as any other day GEX never clears.

SOURCE is the clean pre-extension backup (not the currently-merged file --
that already has the fallback days baked in from the last run and must not
be used as this run's starting point or they'd never come back out).
"""
import json
import math
from datetime import date
from statistics import median

SOURCE_FILE = '../ic_final_strategy_data_pre_owl_extension_backup.json'
TARGET_FILE = '../ic_final_strategy_data.json'
WIDTH = {'SPX': 50.0, 'QQQ': 10.0}
CONTRACTS = {'SPX': 1, 'QQQ': 1}
EXCLUDE_RANGE_FALLBACK_DAYS = {'2026-10-30', '2026-11-05', '2026-11-13'}

base = json.load(open(SOURCE_FILE))
trades = base['trades']
print('local-DB trades (from clean backup):', len(trades))

qqq_first = [r for r in json.load(open('ic_owl_extend.json'))['rows'] if r['symbol'] == 'QQQ']
qqq_retry = [r for _, r, _ in json.load(open('qqq_retry_results2.json'))]
qqq_new = qqq_first + qqq_retry
print('QQQ new rows:', len(qqq_new), sorted(r['day'] for r in qqq_new))

spx_first = json.load(open('ic_owl_extend_spx_gex.json'))['rows']
spx_retry = json.load(open('spx_extra_retry.json'))
spx_new_all = spx_first + spx_retry
spx_new = [r for r in spx_new_all if r['day'] not in EXCLUDE_RANGE_FALLBACK_DAYS]
print('SPX new rows (range-fallback days excluded):', len(spx_new), sorted(r['day'] for r in spx_new))
print('  excluded (range-fallback entries, no longer valid under current rule):',
      sorted(r['day'] for r in spx_new_all if r['day'] in EXCLUDE_RANGE_FALLBACK_DAYS))

# Keep only the fields the report actually uses, so the schema matches the
# local-DB trades exactly (extra fields like exit_reason/entry_time are
# harmless but let's not carry stale/irrelevant keys into the published data).
KEEP = ['day', 'symbol', 'spot', 'EM_pct', 'short_call', 'long_call',
        'short_put', 'long_put', 'net_credit', 'pnl_pct', 'pnl_dollar', 'hit_target']


def clean(r):
    return {k: r[k] for k in KEEP}


new_rows = [clean(r) for r in qqq_new + spx_new]
assert all(r['day'] != '2026-10-28' for r in new_rows), '10-28 should have been excluded upstream'

existing_days = set((t['day'], t['symbol']) for t in trades)
dupes = [r for r in new_rows if (r['day'], r['symbol']) in existing_days]
assert not dupes, f'overlap with existing local-DB trades: {dupes}'

all_trades = trades + new_rows
all_trades.sort(key=lambda t: (t['day'], t['symbol']))
print('combined trades:', len(all_trades))


def recompute_summary(sym_trades):
    n = len(sym_trades)
    pnl_pct = [t['pnl_pct'] for t in sym_trades]
    pnl_dollar = [t['pnl_dollar'] for t in sym_trades]
    wins_d = [p for p in pnl_dollar if p > 0]
    losses_d = [p for p in pnl_dollar if p <= 0]
    gross_profit = sum(wins_d)
    gross_loss = -sum(losses_d)
    mean_d = sum(pnl_dollar) / n
    var_d = sum((p - mean_d) ** 2 for p in pnl_dollar) / (n - 1)
    stderr_d = math.sqrt(var_d / n)
    t_stat = mean_d / stderr_d if stderr_d > 0 else float('inf')
    return {
        'n': n,
        'win_rate': sum(1 for p in pnl_dollar if p > 0) / n,
        'hit_rate': sum(1 for t in sym_trades if t['hit_target']) / n,
        # NOTE: these store pnl_pct/100 (not raw pnl_pct) -- confirmed against
        # the pre-extension data (e.g. SPX sum_pnl=110.30 == sum(pnl_pct)/100
        # for the original 455 trades). Matched here for consistency with
        # what's already embedded in ic_report.html and monthly-data.
        'avg_pnl': sum(pnl_pct) / n / 100,
        'median_pnl': median(pnl_pct) / 100,
        'worst_pnl': min(pnl_pct) / 100,
        'best_pnl': max(pnl_pct) / 100,
        'sum_pnl': sum(pnl_pct) / 100,
        'avg_pnl_dollar': mean_d,
        'median_pnl_dollar': median(pnl_dollar),
        'worst_pnl_dollar': min(pnl_dollar),
        'best_pnl_dollar': max(pnl_dollar),
        'sum_pnl_dollar': sum(pnl_dollar),
        'avg_credit_dollar': sum(t['net_credit'] for t in sym_trades) / n * 100,
        'avg_win_dollar': (sum(wins_d) / len(wins_d)) if wins_d else 0.0,
        'avg_loss_dollar': (-sum(losses_d) / len(losses_d)) if losses_d else 0.0,
        'gross_profit_dollar': gross_profit,
        'gross_loss_dollar': gross_loss,
        'profit_factor': (gross_profit / gross_loss) if gross_loss else float('inf'),
        't_stat': t_stat,
    }


# Sanity check: recomputing on the ORIGINAL (pre-extension) trades alone must
# reproduce the values already embedded in ic_report.html exactly.
for sym in ('SPX', 'QQQ'):
    orig_sym_trades = [t for t in trades if t['symbol'] == sym]
    check = recompute_summary(orig_sym_trades)
    orig = base['summaries'][sym]
    for key in ('n', 'win_rate', 'sum_pnl', 'avg_pnl', 'worst_pnl', 'profit_factor'):
        # loose tolerance: float summation order differs slightly from however the
        # original script summed these, pure floating-point noise at ~1e-4 relative
        assert abs(check[key] - orig[key]) < max(1e-3, abs(orig[key]) * 1e-4), \
            f'{sym}.{key}: recomputed {check[key]} != original {orig[key]}'
print('sanity check passed: recompute_summary matches original pre-extension values')

# t_stat isn't in the standalone JSON (only in ic_report.html's embedded copy from an
# earlier turn) -- check against those known values directly instead.
KNOWN_T_STAT = {'SPX': 2.859096241378026, 'QQQ': 3.1760919257576155}
for sym in ('SPX', 'QQQ'):
    orig_sym_trades = [t for t in trades if t['symbol'] == sym]
    check = recompute_summary(orig_sym_trades)
    assert abs(check['t_stat'] - KNOWN_T_STAT[sym]) < 1e-6, (sym, check['t_stat'], KNOWN_T_STAT[sym])
print('t_stat formula verified against ic_report.html embedded values')

summaries = {}
for sym in ('SPX', 'QQQ'):
    sym_trades = [t for t in all_trades if t['symbol'] == sym]
    s = recompute_summary(sym_trades)
    cap = WIDTH[sym] * 100 * CONTRACTS[sym]
    s['required_capital'] = cap
    s['return_on_capital_pct'] = s['sum_pnl_dollar'] / cap * 100
    summaries[sym] = s

all_days = sorted(set(t['day'] for t in all_trades))
d0, d1 = date.fromisoformat(all_days[0]), date.fromisoformat(all_days[-1])
backtest_years = (d1 - d0).days / 365.0
for sym in ('SPX', 'QQQ'):
    summaries[sym]['annualized_return_on_capital_pct'] = summaries[sym]['return_on_capital_pct'] / backtest_years

print('backtest_years', backtest_years, 'range', all_days[0], '->', all_days[-1])
for sym in ('SPX', 'QQQ'):
    s = summaries[sym]
    print(f"{sym}: n={s['n']} win={s['win_rate']*100:.1f}% sum$={s['sum_pnl_dollar']:+.0f} "
          f"PF={s['profit_factor']:.2f} t={s['t_stat']:.2f} ann={s['annualized_return_on_capital_pct']:.0f}%/yr")

# ---- cum_series: per-symbol running cumulative pnl_pct / pnl_dollar by day ----
cum_series = {}
for sym in ('SPX', 'QQQ'):
    sym_trades = sorted([t for t in all_trades if t['symbol'] == sym], key=lambda t: t['day'])
    cum, cum_dollar = 0.0, 0.0
    series = []
    for t in sym_trades:
        cum += t['pnl_pct'] / 100  # same /100 convention as summaries' avg_pnl/sum_pnl etc.
        cum_dollar += t['pnl_dollar']
        series.append({'day': t['day'], 'cum': cum, 'cum_dollar': cum_dollar})
    cum_series[sym] = series

base['trades'] = all_trades
base['summaries'] = summaries
base['cum_series'] = cum_series
base['backtest_years'] = backtest_years

json.dump(base, open(TARGET_FILE, 'w'), allow_nan=False)
print('wrote', TARGET_FILE)

# ---- monthly-data: per-symbol {month, n, wins, sum_pnl, sum_dollar, win_rate} ----
monthly = {}
for sym in ('SPX', 'QQQ'):
    sym_trades = sorted([t for t in all_trades if t['symbol'] == sym], key=lambda t: t['day'])
    by_month = {}
    for t in sym_trades:
        m = t['day'][:7]
        by_month.setdefault(m, []).append(t)
    rows = []
    for m in sorted(by_month):
        ts = by_month[m]
        rows.append({
            'month': m, 'n': len(ts),
            'wins': sum(1 for t in ts if t['pnl_dollar'] > 0),
            'sum_pnl': sum(t['pnl_pct'] for t in ts) / 100,  # same /100 convention, see recompute_summary
            'sum_dollar': sum(t['pnl_dollar'] for t in ts),
            'win_rate': sum(1 for t in ts if t['pnl_dollar'] > 0) / len(ts),
        })
    monthly[sym] = rows

json.dump(monthly, open('ic_monthly_data_extended.json', 'w'), allow_nan=False)
print('wrote ic_monthly_data_extended.json')
for sym in ('SPX', 'QQQ'):
    print(sym, 'last 2 months:', monthly[sym][-2:])
