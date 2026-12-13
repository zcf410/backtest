import sys, time, json
sys.path.insert(0, '.')
import sqlite3
import pandas as pd
import requests
from ic_lib import DB, SYMBOLS, NY, day_opt_frame, load_underlying
from ic_gex_backtest import compute_gex as local_compute_gex

TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJtYW51YWxfZjg5NTcxYTFhNjY4IiwiZW1haWwiOiJ4dWRvbmd3dWNuQGdtYWlsLmNvbSIsIm5hbWUiOiJMYXJyeSBYdSIsImV4cCI6MTc5MzUwNjE0OH0.UhSaP_5aj4z64LTVzM4eY1lBCgIsUlY-i2eNnLo0TUs"
BASE = "https://owl-336052484516.us-central1.run.app"
CHECKPOINTS = ["10:00", "10:30", "11:00", "11:30", "12:00"]

DAYS = ['2026-09-14','2026-09-15','2026-09-16','2026-09-17','2026-09-18',
        '2026-09-21','2026-09-22','2026-09-23','2026-09-24','2026-09-25',
        '2026-09-28','2026-09-29','2026-09-30','2026-10-01','2026-10-02',
        '2026-10-05','2026-10-06','2026-10-07','2026-10-08','2026-10-09',
        '2026-10-12','2026-10-13','2026-10-14','2026-10-15','2026-10-16',
        '2026-10-19','2026-10-20','2026-10-21','2026-10-22','2026-10-23']


def fetch_owl(underlying, day, at):
    r = requests.get(f"{BASE}/api/v1/user/options/gex_walls",
                      params={"underlying": underlying, "day": day, "at": at, "n": 3},
                      headers={"Authorization": f"Bearer {TOKEN}"}, timeout=20)
    if r.status_code != 200:
        return None, r.status_code, r.text[:200]
    return r.json(), 200, None


def main():
    con = sqlite3.connect(DB)
    rows = []
    rate_limited = False
    for symbol in ('SPX', 'QQQ'):
        und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
        for day in DAYS:
            if rate_limited:
                break
            day_df = und[und.day == day].set_index('t')
            odf = day_opt_frame(con, day, SYMBOLS[symbol]['opt_prefix'])
            if odf.empty:
                continue
            for cp in CHECKPOINTS:
                bars = day_df.between_time(cp, cp)
                if bars.empty:
                    continue
                spot_local = bars.iloc[0]['o']
                t = bars.index[0]
                local_gex = local_compute_gex(spot_local, t, odf)

                owl_data, status, err = fetch_owl(symbol, day, cp)
                if status == 429:
                    print(f'RATE LIMITED at {symbol} {day} {cp}: {err}')
                    rate_limited = True
                    break
                if owl_data is None:
                    print(f'  error {symbol} {day} {cp}: status={status} {err}')
                    continue
                row = owl_data.get('row', {})
                owl_net = row.get('net')
                owl_spot = row.get('spot')
                rows.append({
                    'symbol': symbol, 'day': day, 'at': cp,
                    'local_spot': spot_local, 'owl_spot': owl_spot,
                    'local_gex': local_gex, 'owl_net': owl_net,
                    'local_sign': (local_gex > 0) if local_gex is not None else None,
                    'owl_sign': (owl_net > 0) if owl_net is not None else None,
                    'call_wall': row.get('call_wall'), 'put_wall': row.get('put_wall'), 'flip': row.get('flip'),
                })
                time.sleep(0.05)
            print(f'{symbol} {day}: done', flush=True)
    con.close()
    df = pd.DataFrame(rows)
    df.to_csv('owl_gex_compare.csv', index=False)
    print('\ntotal rows:', len(df))
    if len(df):
        valid = df.dropna(subset=['local_sign', 'owl_sign'])
        agree = (valid.local_sign == valid.owl_sign).mean()
        print(f'sign agreement: {agree*100:.1f}% ({len(valid)} comparable rows)')
        print(df[df.local_sign != df.owl_sign][['symbol','day','at','local_gex','owl_net','local_sign','owl_sign']].to_string(index=False))


if __name__ == '__main__':
    main()
