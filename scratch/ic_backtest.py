import sys, json, time
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
from ic_lib import DB, SYMBOLS, NY, RISK_FREE, bs_delta, implied_vol, day_opt_frame, load_underlying

ENTRY_TIME_STR = "10:00"
WIDTH = 20.0
TARGET_DELTA = 0.15
STOP_MULT = 3.0          # set to None to disable stop
ZERO_OUT_THRESH = 0.01   # combined 4-leg cost-to-close threshold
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


def analyze_entry(con, symbol, day, spot, entry_t, entry_ts, odf):
    cfg = SYMBOLS[symbol]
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

    call_em_strike = calls.iloc[(calls.strike - (spot + EM)).abs().argmin()]['strike']
    put_em_strike = puts.iloc[(puts.strike - (spot - EM)).abs().argmin()]['strike']

    pre = odf[odf.ts < entry_ts]
    call_vol = pre[pre.right == 'C'].groupby('strike')['v'].sum()
    put_vol = pre[pre.right == 'P'].groupby('strike')['v'].sum()
    call_wall_strike = call_vol.idxmax() if not call_vol.empty else None
    put_wall_strike = put_vol.idxmax() if not put_vol.empty else None

    otm_calls = calls[calls.strike > spot].reset_index(drop=True)
    otm_puts = puts[puts.strike < spot].sort_values('strike', ascending=False).reset_index(drop=True)
    call_delta_strike = find_delta_strike(otm_calls, 'C', TARGET_DELTA, spot, T)
    put_delta_strike = find_delta_strike(otm_puts, 'P', TARGET_DELTA, spot, T)

    call_candidates = {'wall': call_wall_strike, 'em': call_em_strike, 'delta015': call_delta_strike}
    put_candidates = {'wall': put_wall_strike, 'em': put_em_strike, 'delta015': put_delta_strike}
    call_valid = {k: v for k, v in call_candidates.items() if v is not None}
    put_valid = {k: v for k, v in put_candidates.items() if v is not None}
    if not call_valid or not put_valid:
        return None
    safest_call_method = max(call_valid, key=lambda k: call_valid[k])
    safest_put_method = min(put_valid, key=lambda k: put_valid[k])
    safest_call = call_valid[safest_call_method]
    safest_put = put_valid[safest_put_method]

    long_call_target = safest_call + WIDTH
    long_put_target = safest_put - WIDTH
    long_call = calls.iloc[(calls.strike - long_call_target).abs().argmin()]['strike']
    long_put = puts.iloc[(puts.strike - long_put_target).abs().argmin()]['strike']
    if long_call == safest_call or long_put == safest_put:
        return None

    def px(df, strike):
        r = df.loc[df.strike == strike, 'price']
        return float(r.iloc[0]) if len(r) else None

    sc_px, lc_px = px(calls, safest_call), px(calls, long_call)
    sp_px, lp_px = px(puts, safest_put), px(puts, long_put)
    if None in (sc_px, lc_px, sp_px, lp_px):
        return None
    net_credit = (sc_px - lc_px) + (sp_px - lp_px)
    if net_credit <= 0:
        return None

    return dict(
        spot=spot, EM=EM, T=T,
        short_call=safest_call, long_call=long_call, short_call_method=safest_call_method,
        short_put=safest_put, long_put=long_put, short_put_method=safest_put_method,
        call_candidates=call_candidates, put_candidates=put_candidates,
        net_credit=net_credit,
    )


def simulate_exit(con, symbol, day, entry_ts, pos):
    cfg = SYMBOLS[symbol]
    prefix = cfg['opt_prefix']

    def contract_name(right, strike):
        yymmdd = day[2:4] + day[5:7] + day[8:10]
        strike_code = f'{int(round(strike*1000)):08d}'
        return f'{prefix}{yymmdd}{right}{strike_code}'

    legs = {
        'sc': contract_name('C', pos['short_call']), 'lc': contract_name('C', pos['long_call']),
        'sp': contract_name('P', pos['short_put']), 'lp': contract_name('P', pos['long_put']),
    }
    frames = {}
    for key, contract in legs.items():
        t = pd.read_sql('select ts,c from opt_1m where day=? and contract=? and ts>=? order by ts',
                         con, params=(day, contract, entry_ts))
        if t.empty:
            return None
        frames[key] = t.rename(columns={'c': key})

    m = frames['sc']
    for key in ('lc', 'sp', 'lp'):
        m = pd.merge_asof(m.sort_values('ts'), frames[key].sort_values('ts'), on='ts', direction='nearest')
    m = m.sort_values('ts').reset_index(drop=True)
    m['ic_cost'] = (m['sc'] - m['lc']) + (m['sp'] - m['lp'])

    net_credit = pos['net_credit']
    stop_level = STOP_MULT * net_credit if STOP_MULT else None

    exit_val, exit_reason, exit_ts = None, None, None
    for _, row in m.iterrows():
        if row['ic_cost'] <= ZERO_OUT_THRESH:
            exit_val, exit_reason, exit_ts = row['ic_cost'], 'zero_out', row['ts']
            break
        if stop_level is not None and row['ic_cost'] >= stop_level:
            exit_val, exit_reason, exit_ts = row['ic_cost'], 'stopped', row['ts']
            break
    if exit_val is None:
        last = m.iloc[-1]
        exit_val, exit_reason, exit_ts = last['ic_cost'], 'eod', last['ts']

    pnl_dollar = (net_credit - exit_val) * MULT
    return dict(exit_val=exit_val, exit_reason=exit_reason, pnl_dollar=pnl_dollar,
                pnl_pct=(net_credit - exit_val) / net_credit)


def run(symbols=('SPX', 'QQQ'), day_filter=None, verbose_every=50):
    con = sqlite3.connect(DB)
    all_trades = []
    for symbol in symbols:
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        days = sorted(und.day.unique())
        if day_filter:
            days = [d for d in days if day_filter(d)]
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
            pos = analyze_entry(con, symbol, day, spot, entry_t, entry_ts, odf)
            if pos is None:
                continue
            res = simulate_exit(con, symbol, day, entry_ts, pos)
            if res is None:
                continue
            rec = {'day': day, 'symbol': symbol, **pos, **res}
            del rec['call_candidates'], rec['put_candidates']
            all_trades.append(rec)
            n_done += 1
            if verbose_every and n_done % verbose_every == 0:
                print(f'{symbol} {day}: done {n_done}/{len(days)}', flush=True)
    con.close()
    return pd.DataFrame(all_trades)


if __name__ == '__main__':
    t0 = time.time()
    df = run(day_filter=lambda d: d >= '2026-10-01')
    print(df[['day','symbol','short_call','short_call_method','short_put','short_put_method','net_credit','exit_val','exit_reason','pnl_dollar']].to_string(index=False))
    print('elapsed', time.time()-t0)
