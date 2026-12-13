"""
Same idea as ic_dynamic_width.py (narrow wings in a high-vol regime to cap
tail loss) but with a DIFFERENT, forward-looking vol signal: the ATM
straddle price at entry (EM_pct -- already computed as part of every trade
in this project, no new data source needed) instead of trailing REALIZED
range. EM_pct is the options market's OWN priced-in expectation for that
day's move, measured at entry time itself -- not a lagging multi-day
average of what already happened.

Regime: EM_pct at entry, ranked against the EXPANDING history of all prior
days' EM_pct for that symbol (only days strictly before today -- no
lookahead). > 75th percentile of that history -> narrow width (same halved
values as ic_dynamic_width.py: SPX 25pt, QQQ 5pt); otherwise unchanged
(SPX 50pt, QQQ 10pt). Delta stays fixed at 0.15 (dynamic delta already
tested and rejected).
"""
import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import ic_final
from ic_final import build_entry, fetch_merged_path, ZERO_OUT_THRESH, MULT
from ic_gex_backtest import compute_gex, CHECKPOINTS as GEX_CHECKPOINTS
from ic_lib import DB, SYMBOLS, load_underlying, day_opt_frame

WIDTH_NORMAL = {'SPX': 50.0, 'QQQ': 10.0}
WIDTH_HIGH_VOL = {'SPX': 25.0, 'QQQ': 5.0}
USE_GEX = {'SPX': True, 'QQQ': False}
BURN_IN = 60
HI_PCT = 0.75


def find_gex_positive_entry(day_df, odf):
    for cp in GEX_CHECKPOINTS:
        bars = day_df.between_time(cp, cp)
        if bars.empty:
            continue
        spot, t = bars.iloc[0]['o'], bars.index[0]
        gex = compute_gex(spot, t, odf)
        if gex is not None and gex > 0:
            return t, spot, gex
    return None


def get_em_pct(spot, entry_ts, odf):
    at_entry = odf[odf.ts >= entry_ts].sort_values('ts').groupby('contract').first().reset_index()
    at_entry = at_entry[['contract', 'right', 'strike', 'c']].rename(columns={'c': 'price'})
    calls = at_entry[at_entry.right == 'C'].sort_values('strike').reset_index(drop=True)
    puts = at_entry[at_entry.right == 'P'].sort_values('strike').reset_index(drop=True)
    if calls.empty or puts.empty:
        return None
    atm_call = calls.iloc[(calls.strike - spot).abs().argmin()]
    atm_put = puts.iloc[(puts.strike - spot).abs().argmin()]
    em = atm_call['price'] + atm_put['price']
    return em / spot * 100


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        em_history = []  # EM_pct values for days strictly before the current one
        n_done = 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue

            if USE_GEX[symbol]:
                found = find_gex_positive_entry(day_df, odf)
                if found is None:
                    continue
                entry_t, spot, _ = found
            else:
                bars = day_df.between_time('10:00', '10:00')
                if bars.empty:
                    continue
                spot, entry_t = bars.iloc[0]['o'], bars.index[0]

            entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)
            em_pct_today = get_em_pct(spot, entry_ts, odf)
            if em_pct_today is None:
                continue

            if len(em_history) < BURN_IN:
                tier = 'normal'
            else:
                pct_rank = sum(1 for h in em_history if h <= em_pct_today) / len(em_history)
                tier = 'narrow' if pct_rank > HI_PCT else 'normal'
            em_history.append(em_pct_today)

            ic_final.WIDTH = WIDTH_HIGH_VOL[symbol] if tier == 'narrow' else WIDTH_NORMAL[symbol]
            pos = build_entry(symbol, day, spot, entry_t, entry_ts, odf)
            if pos is None:
                continue
            m = fetch_merged_path(con, symbol, day, entry_ts, pos)
            if m is None or m.empty:
                continue

            hit = m[m.ic_cost <= ZERO_OUT_THRESH]
            if len(hit):
                exit_val, exit_reason = hit.iloc[0]['ic_cost'], 'zero_out'
            else:
                exit_val, exit_reason = m.iloc[-1]['ic_cost'], 'eod'
            pnl_dollar = (pos['net_credit'] - exit_val) * MULT
            rows.append({'day': day, 'symbol': symbol, 'width_tier': tier, 'width': ic_final.WIDTH,
                         'em_pct_entry': em_pct_today, **pos,
                         'exit_val': exit_val, 'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar,
                         'pnl_pct': (pos['net_credit'] - exit_val) / pos['net_credit'] * 100,
                         'hit_target': exit_reason == 'zero_out'})
            n_done += 1
            if n_done % 100 == 0:
                print(f'{symbol} {day}: {n_done} done', flush=True)
        print(f'{symbol} TOTAL: {n_done} entries of {len(days)} days', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_dynamic_width_iv.csv', index=False)
    for sym in ('SPX', 'QQQ'):
        d = df[df.symbol == sym]
        n = len(d)
        gross_p = d.pnl_dollar[d.pnl_dollar > 0].sum()
        gross_l = -d.pnl_dollar[d.pnl_dollar < 0].sum()
        pf = gross_p / gross_l if gross_l else float('inf')
        print(f"\n=== {sym} (n={n}) ===")
        print(f"  win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} "
              f"worst=${d.pnl_dollar.min():.0f} PF={pf:.2f}")
        print('  width tier counts:', d.width_tier.value_counts().to_dict())
        for tier in ('narrow', 'normal'):
            ds = d[d.width_tier == tier]
            if len(ds):
                gp = ds.pnl_dollar[ds.pnl_dollar > 0].sum()
                gl = -ds.pnl_dollar[ds.pnl_dollar < 0].sum()
                pf2 = gp / gl if gl else float('inf')
                print(f'    {tier:7s}: n={len(ds)} win={(ds.pnl_dollar>0).mean()*100:.1f}% '
                      f'sum$={ds.pnl_dollar.sum():+.0f} worst=${ds.pnl_dollar.min():.0f} PF={pf2:.2f}')
    print('\nelapsed', time.time() - t0)
