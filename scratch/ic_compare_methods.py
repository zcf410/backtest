import sys, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
from ic_lib import DB, SYMBOLS, NY, RISK_FREE, bs_delta, implied_vol, day_opt_frame, load_underlying

ENTRY_TIME_STR = "10:00"
WIDTH = 20.0
TARGET_DELTA = 0.15
ZERO_OUT_THRESH = 0.01
MULT = 100


def find_delta_strike(rows, right, target, spot, T):
    best_strike, best_diff = None, None
    for _, row in rows.iterrows():
        iv = implied_vol(row['price'], spot, row['strike'], T, RISK_FREE, right)
        if iv is None:
            continue
        delta = bs_delta(spot, row['strike'], T, RISK_FREE, iv, right)
        diff = abs(abs(delta) - target)
        if best_diff is None or diff < best_diff:
            best_diff, best_strike = diff, row['strike']
        if abs(delta) < target * 0.3:
            break
    return best_strike


def nearest(df, target):
    return df.iloc[(df.strike - target).abs().argmin()]['strike']


def analyze_entry(symbol, day, spot, entry_t, entry_ts, odf):
    close_t = entry_t.normalize() + pd.Timedelta(hours=16)
    T = (close_t - entry_t).total_seconds() / (365 * 24 * 3600)

    at_entry = odf[odf.ts >= entry_ts].sort_values('ts').groupby('contract').first().reset_index()
    at_entry = at_entry[['contract', 'right', 'strike', 'c']].rename(columns={'c': 'price'})
    calls = at_entry[at_entry.right == 'C'].sort_values('strike').reset_index(drop=True)
    puts = at_entry[at_entry.right == 'P'].sort_values('strike').reset_index(drop=True)
    if calls.empty or puts.empty:
        return None

    atm_call_row = calls.iloc[(calls.strike - spot).abs().argmin()]
    atm_put_row = puts.iloc[(puts.strike - spot).abs().argmin()]
    EM = atm_call_row['price'] + atm_put_row['price']

    call_em_strike = nearest(calls, spot + EM)
    put_em_strike = nearest(puts, spot - EM)

    pre = odf[odf.ts < entry_ts]
    call_vol = pre[pre.right == 'C'].groupby('strike')['v'].sum()
    put_vol = pre[pre.right == 'P'].groupby('strike')['v'].sum()
    call_wall_strike = call_vol.idxmax() if not call_vol.empty else None
    put_wall_strike = put_vol.idxmax() if not put_vol.empty else None

    otm_calls = calls[calls.strike > spot].reset_index(drop=True)
    otm_puts = puts[puts.strike < spot].sort_values('strike', ascending=False).reset_index(drop=True)
    call_delta_strike = find_delta_strike(otm_calls, 'C', TARGET_DELTA, spot, T)
    put_delta_strike = find_delta_strike(otm_puts, 'P', TARGET_DELTA, spot, T)
    if call_delta_strike is None or put_delta_strike is None:
        return None

    call_valid = {k: v for k, v in {'wall': call_wall_strike, 'em': call_em_strike, 'delta015': call_delta_strike}.items() if v is not None}
    put_valid = {k: v for k, v in {'wall': put_wall_strike, 'em': put_em_strike, 'delta015': put_delta_strike}.items() if v is not None}
    if not call_valid or not put_valid:
        return None
    safest_call_method = max(call_valid, key=lambda k: call_valid[k])
    safest_put_method = min(put_valid, key=lambda k: put_valid[k])
    safest_call, safest_put = call_valid[safest_call_method], put_valid[safest_put_method]

    def build(short_call, short_put):
        long_call = nearest(calls, short_call + WIDTH)
        long_put = nearest(puts, short_put - WIDTH)
        if long_call == short_call or long_put == short_put:
            return None

        def px(df, strike):
            r = df.loc[df.strike == strike, 'price']
            return float(r.iloc[0]) if len(r) else None
        sc_px, lc_px = px(calls, short_call), px(calls, long_call)
        sp_px, lp_px = px(puts, short_put), px(puts, long_put)
        if None in (sc_px, lc_px, sp_px, lp_px):
            return None
        net_credit = (sc_px - lc_px) + (sp_px - lp_px)
        if net_credit <= 0:
            return None
        return dict(short_call=short_call, long_call=long_call, short_put=short_put, long_put=long_put, net_credit=net_credit)

    safest_pos = build(safest_call, safest_put)
    delta_pos = build(call_delta_strike, put_delta_strike)
    if safest_pos is None or delta_pos is None:
        return None

    return dict(spot=spot, EM=EM, T=T,
                safest_call_method=safest_call_method, safest_put_method=safest_put_method,
                safest=safest_pos, delta_only=delta_pos)


def fetch_legs_prices(con, symbol, day, entry_ts, strikes_rights):
    """strikes_rights: set of (right, strike). Returns dict[(right,strike)] -> DataFrame[ts, price]."""
    prefix = SYMBOLS[symbol]['opt_prefix']

    def contract_name(right, strike):
        yymmdd = day[2:4] + day[5:7] + day[8:10]
        strike_code = f'{int(round(strike*1000)):08d}'
        return f'{prefix}{yymmdd}{right}{strike_code}'

    out = {}
    for right, strike in strikes_rights:
        contract = contract_name(right, strike)
        t = pd.read_sql('select ts,c from opt_1m where day=? and contract=? and ts>=? order by ts',
                         con, params=(day, contract, entry_ts))
        if t.empty:
            return None
        out[(right, strike)] = t.rename(columns={'c': f'{right}{strike}'})
    return out


def merge_legs(leg_frames, keys):
    m = leg_frames[keys[0]]
    for k in keys[1:]:
        m = pd.merge_asof(m.sort_values('ts'), leg_frames[k].sort_values('ts'), on='ts', direction='nearest')
    return m.sort_values('ts').reset_index(drop=True)


def simulate_no_stop(m, col_sc, col_lc, col_sp, col_lp, net_credit):
    ic_cost = (m[col_sc] - m[col_lc]) + (m[col_sp] - m[col_lp])
    hit = ic_cost[ic_cost <= ZERO_OUT_THRESH]
    exit_val = hit.iloc[0] if len(hit) else ic_cost.iloc[-1]
    return (net_credit - exit_val) * MULT


def run():
    con = sqlite3.connect(DB)
    rows = []
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        n_done = 0
        for day in days:
            day_df = und[und.day == day].set_index('t')
            entry_bars = day_df.between_time(ENTRY_TIME_STR, ENTRY_TIME_STR)
            if entry_bars.empty:
                continue
            spot = entry_bars.iloc[0]['o']
            entry_t = entry_bars.index[0]
            entry_ts = int(entry_t.tz_convert('UTC').timestamp() * 1000)
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue
            res = analyze_entry(symbol, day, spot, entry_t, entry_ts, odf)
            if res is None:
                continue
            s, d = res['safest'], res['delta_only']
            needed = {('C', s['short_call']), ('C', s['long_call']), ('P', s['short_put']), ('P', s['long_put']),
                      ('C', d['short_call']), ('C', d['long_call']), ('P', d['short_put']), ('P', d['long_put'])}
            legs = fetch_legs_prices(con, symbol, day, entry_ts, needed)
            if legs is None:
                continue
            m = merge_legs(legs, list(legs.keys()))

            pnl_safest = simulate_no_stop(m, f"C{s['short_call']}", f"C{s['long_call']}", f"P{s['short_put']}", f"P{s['long_put']}", s['net_credit'])
            pnl_delta = simulate_no_stop(m, f"C{d['short_call']}", f"C{d['long_call']}", f"P{d['short_put']}", f"P{d['long_put']}", d['net_credit'])
            same = (s['short_call']==d['short_call']) and (s['short_put']==d['short_put'])
            rows.append(dict(day=day, symbol=symbol, same_position=same,
                              safest_call_method=res['safest_call_method'], safest_put_method=res['safest_put_method'],
                              net_credit_safest=s['net_credit'], net_credit_delta=d['net_credit'],
                              pnl_safest=pnl_safest, pnl_delta=pnl_delta))
            n_done += 1
            if n_done % 50 == 0:
                print(f'{symbol} {day}: {n_done}/{len(days)}', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_method_compare.csv', index=False)
    for sym in ['SPX', 'QQQ']:
        d = df[df.symbol == sym]
        print(f"\n{sym}: n={len(d)}  same_position={d.same_position.mean()*100:.1f}%")
        print(f"  SAFEST-of-3: win={ (d.pnl_safest>0).mean()*100:.1f}%  sum$={d.pnl_safest.sum():+.0f}  worst=${d.pnl_safest.min():.0f}")
        print(f"  ALWAYS delta015: win={ (d.pnl_delta>0).mean()*100:.1f}%  sum$={d.pnl_delta.sum():+.0f}  worst=${d.pnl_delta.min():.0f}")
    print('elapsed', time.time() - t0)
