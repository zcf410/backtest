import sys, time, json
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


def build_entry(symbol, day, spot, entry_t, entry_ts, odf):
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

    otm_calls = calls[calls.strike > spot].reset_index(drop=True)
    otm_puts = puts[puts.strike < spot].sort_values('strike', ascending=False).reset_index(drop=True)
    short_call = find_delta_strike(otm_calls, 'C', TARGET_DELTA, spot, T)
    short_put = find_delta_strike(otm_puts, 'P', TARGET_DELTA, spot, T)
    if short_call is None or short_put is None:
        return None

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

    return dict(spot=spot, EM=EM, EM_pct=EM/spot*100, T=T,
                short_call=short_call, long_call=long_call,
                short_put=short_put, long_put=long_put, net_credit=net_credit)


def fetch_merged_path(con, symbol, day, entry_ts, pos):
    prefix = SYMBOLS[symbol]['opt_prefix']

    def contract_name(right, strike):
        yymmdd = day[2:4] + day[5:7] + day[8:10]
        strike_code = f'{int(round(strike*1000)):08d}'
        return f'{prefix}{yymmdd}{right}{strike_code}'

    legs = {'sc': contract_name('C', pos['short_call']), 'lc': contract_name('C', pos['long_call']),
            'sp': contract_name('P', pos['short_put']), 'lp': contract_name('P', pos['long_put'])}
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
    return m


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
            rows.append({'day': day, 'symbol': symbol, **pos, 'exit_val': exit_val,
                         'exit_reason': exit_reason, 'pnl_dollar': pnl_dollar,
                         'pnl_pct': (pos['net_credit']-exit_val)/pos['net_credit']*100,
                         'hit_target': exit_reason == 'zero_out'})
            n_done += 1
            if n_done % 50 == 0:
                print(f'{symbol} {day}: {n_done}/{len(days)}', flush=True)
    con.close()
    return pd.DataFrame(rows)


if __name__ == '__main__':
    t0 = time.time()
    df = run()
    df.to_csv('ic_trades_final.csv', index=False)
    for sym in ['SPX', 'QQQ']:
        d = df[df.symbol == sym]
        print(f"{sym}: n={len(d)} win={(d.pnl_dollar>0).mean()*100:.1f}% sum$={d.pnl_dollar.sum():+.0f} worst=${d.pnl_dollar.min():.0f} avg_credit=${d.net_credit.mean()*100:.0f}")
    print('elapsed', time.time() - t0)
