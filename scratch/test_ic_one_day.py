import sys
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
from ic_lib import DB, SYMBOLS, NY, RISK_FREE, bs_delta, implied_vol, day_opt_frame, load_underlying

ENTRY_TIME = pd.Timestamp("10:00").time()
MARKET_CLOSE = pd.Timestamp("16:00").time()
WIDTH = 20.0
TARGET_DELTA = 0.15

def analyze_day(con, symbol, day, und_bars_day):
    cfg = SYMBOLS[symbol]
    prefix = cfg['opt_prefix']
    d2 = und_bars_day.set_index('t')
    entry_bars = d2.between_time(str(ENTRY_TIME)[:5], str(ENTRY_TIME)[:5])
    if entry_bars.empty:
        print('no entry bar'); return None
    spot = entry_bars.iloc[0]['o']
    entry_t = entry_bars.index[0]
    entry_ts = int(entry_t.tz_convert('UTC').timestamp()*1000)
    close_t = entry_t.normalize() + pd.Timedelta(hours=16)
    T = (close_t - entry_t).total_seconds() / (365*24*3600)

    odf = day_opt_frame(con, day, prefix)
    if odf.empty:
        print('no opt data'); return None

    # price at entry: first tick >= entry_ts per contract
    at_entry = odf[odf.ts >= entry_ts].sort_values('ts').groupby('contract').first().reset_index()
    at_entry = at_entry[['contract','right','strike','c']].rename(columns={'c':'price'})

    calls = at_entry[at_entry.right=='C'].sort_values('strike').reset_index(drop=True)
    puts = at_entry[at_entry.right=='P'].sort_values('strike').reset_index(drop=True)
    if calls.empty or puts.empty:
        print('missing calls/puts'); return None

    # ATM strike + EM
    atm_strike = calls.iloc[(calls.strike-spot).abs().argmin()]['strike']
    atm_call_px = calls.loc[calls.strike==atm_strike,'price']
    atm_put_px = puts.iloc[(puts.strike-spot).abs().argmin()]
    atm_call_row = calls.iloc[(calls.strike-spot).abs().argmin()]
    atm_put_row = puts.iloc[(puts.strike-spot).abs().argmin()]
    EM = atm_call_row['price'] + atm_put_row['price']
    print(f'{symbol} {day}: spot={spot:.2f} ATM~{atm_call_row.strike} EM={EM:.2f} ({EM/spot*100:.2f}%) T={T:.5f}')

    call_em_target = spot + EM
    put_em_target = spot - EM
    call_em_strike = calls.iloc[(calls.strike-call_em_target).abs().argmin()]['strike']
    put_em_strike = puts.iloc[(puts.strike-put_em_target).abs().argmin()]['strike']

    # volume-based wall: sum v from 09:30 to entry per strike
    pre = odf[(odf.ts < entry_ts)]
    call_vol = pre[pre.right=='C'].groupby('strike')['v'].sum()
    put_vol = pre[pre.right=='P'].groupby('strike')['v'].sum()
    call_wall_strike = call_vol.idxmax() if not call_vol.empty else None
    put_wall_strike = put_vol.idxmax() if not put_vol.empty else None

    # delta 0.15 strike: scan OTM calls above spot, OTM puts below spot
    otm_calls = calls[calls.strike > spot].reset_index(drop=True)
    otm_puts = puts[puts.strike < spot].sort_values('strike', ascending=False).reset_index(drop=True)

    def find_delta_strike(rows, right, target):
        best_strike, best_diff = None, None
        for _, row in rows.iterrows():
            iv = implied_vol(row['price'], spot, row['strike'], T, RISK_FREE, right)
            if iv is None:
                continue
            delta = bs_delta(spot, row['strike'], T, RISK_FREE, iv, right)
            diff = abs(abs(delta) - target)
            if best_diff is None or diff < best_diff:
                best_diff, best_strike = diff, row['strike']
            if abs(delta) < target * 0.3:  # deltas only shrink further OTM -- early exit once well past target
                break
        return best_strike

    call_delta_strike = find_delta_strike(otm_calls, 'C', TARGET_DELTA)
    put_delta_strike = find_delta_strike(otm_puts, 'P', TARGET_DELTA)

    print(f'  CALL side: wall={call_wall_strike} EM={call_em_strike} delta015={call_delta_strike}')
    print(f'  PUT  side: wall={put_wall_strike} EM={put_em_strike} delta015={put_delta_strike}')

    call_candidates = [x for x in [call_wall_strike, call_em_strike, call_delta_strike] if x is not None]
    put_candidates = [x for x in [put_wall_strike, put_em_strike, put_delta_strike] if x is not None]
    if not call_candidates or not put_candidates:
        print('  missing candidate(s), skip'); return None
    safest_call = max(call_candidates)
    safest_put = min(put_candidates)
    print(f'  SAFEST: call={safest_call} put={safest_put}  (spot={spot:.2f})')
    return dict(day=day, symbol=symbol, spot=spot, EM=EM, safest_call=safest_call, safest_put=safest_put)


con = sqlite3.connect(DB)
days_to_test = ['2026-10-20','2026-10-21','2026-10-22','2026-10-23']
for symbol in ['SPX','QQQ']:
    und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
    for day in days_to_test:
        day_df = und[und.day==day]
        if day_df.empty: continue
        analyze_day(con, symbol, day, day_df)
con.close()
