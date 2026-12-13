import sys
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import numpy as np
from ic_lib import DB, SYMBOLS, NY, RISK_FREE, bs_gamma, implied_vol, day_opt_frame, load_underlying

CHECKPOINTS = ["10:00", "10:30", "11:00", "11:30", "12:00"]
STRIKE_BAND_PCT = 0.05  # only sum gamma within +-5% of spot


def compute_gex(symbol, day, spot, checkpoint_t, odf):
    close_t = checkpoint_t.normalize() + pd.Timedelta(hours=16)
    T = (close_t - checkpoint_t).total_seconds() / (365 * 24 * 3600)
    checkpoint_ts = int(checkpoint_t.tz_convert('UTC').timestamp() * 1000)

    lo, hi = spot * (1 - STRIKE_BAND_PCT), spot * (1 + STRIKE_BAND_PCT)
    band = odf[(odf.strike >= lo) & (odf.strike <= hi)]
    if band.empty:
        return None, 0

    # price at checkpoint (last available at/before checkpoint) + cumulative volume up to checkpoint
    prices = band[band.ts <= checkpoint_ts].sort_values('ts').groupby(['right','strike']).last().reset_index()
    vols = band[band.ts <= checkpoint_ts].groupby(['right','strike'])['v'].sum().reset_index()
    m = pd.merge(prices[['right','strike','c']], vols, on=['right','strike'])
    if m.empty:
        return None, 0

    gex = 0.0
    n_strikes = 0
    for _, row in m.iterrows():
        iv = implied_vol(row['c'], spot, row['strike'], T, RISK_FREE, row['right'])
        if iv is None:
            continue
        g = bs_gamma(spot, row['strike'], T, RISK_FREE, iv)
        sign = 1 if row['right'] == 'C' else -1
        gex += sign * g * row['v']
        n_strikes += 1
    return gex, n_strikes


con = sqlite3.connect(DB)
for symbol in ['SPX', 'QQQ']:
    und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
    days = sorted(und.day.unique())[-6:]
    for day in days:
        day_df = und[und.day == day].set_index('t')
        odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
        if odf.empty:
            continue
        print(f'{symbol} {day}:')
        for cp in CHECKPOINTS:
            bars = day_df.between_time(cp, cp)
            if bars.empty:
                continue
            spot = bars.iloc[0]['o']
            t = bars.index[0]
            gex, n = compute_gex(symbol, day, spot, t, odf)
            if gex is None:
                print(f'  {cp}: no data'); continue
            print(f'  {cp}: spot={spot:.2f} GEX_proxy={gex:+.1f} (n={n} strikes)  -> {"POSITIVE" if gex>0 else "negative"}')
con.close()
