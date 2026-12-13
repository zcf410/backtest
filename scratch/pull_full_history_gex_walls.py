"""
Paced background puller: fetches OWL's real /gex_walls series for every SPX
trading day in the local DB's history (2024-10-16 to 2026-10-23), respecting
OWL's own rate limit -- "20 not-yet-built days per hour; days already built
(and today) are free" (confirmed via a live 429 response body). Paces new
fetches at one per PACE_SECS (190s => ~18.9/hour, safely under the 20/hour cap)
and backs off hard on an unexpected 429 (shouldn't happen at this pace, but
cheap insurance). Already-cached days (CACHE_DIR/GEXWALLS_SPX_<day>.json) are
skipped for free -- this includes the ~20 November days and 2024-10-16 already
pulled in earlier sessions, so this resumes rather than re-paying for those.

Expected to take roughly a day of wall-clock time for the remaining ~485ish
uncached days (508 total trading days - already cached). Safe to interrupt and
rerun at any time -- it just picks up wherever the cache left off. Progress can
be checked via: ls /tmp/ic_november_cache/GEXWALLS_SPX_*.json | wc -l

Once this finishes, ic_full_history_gex_monitor_realgex.py (not yet written --
build it the same way ic_november_owl_realgex.py was built, but iterating the
full local-DB day list instead of November only) can rebuild the full-history
continuous-monitoring backtest using OWL's real GEX instead of the proxy.
"""
import sys
import json
import time
import sqlite3
import urllib.request
import urllib.parse
from pathlib import Path
sys.path.insert(0, '.')
from ic_lib import DB, SYMBOLS, load_underlying

TOKEN_FILE = Path('../live/owl_token.txt')
BASE = 'https://owl-336052484516.us-central1.run.app'
CACHE_DIR = Path('/tmp/ic_november_cache')
CACHE_DIR.mkdir(parents=True, exist_ok=True)
PACE_SECS = 190
BACKOFF_SECS = 360


def fetch_one(symbol, day):
    token = TOKEN_FILE.read_text().strip()
    params = {'underlying': symbol, 't': '10:00', 'day': day}
    url = BASE + '/api/v1/user/options/gex_walls?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def run():
    con = sqlite3.connect(DB)
    symbol = 'SPX'
    und = load_underlying(con, SYMBOLS[symbol]['und_sym'])
    days = sorted(und.day.unique())
    con.close()

    total = len(days)
    n_cached, n_fetched, n_retried = 0, 0, 0
    for i, day in enumerate(days):
        f = CACHE_DIR / f'GEXWALLS_{symbol}_{day}.json'
        if f.exists():
            n_cached += 1
            continue
        while True:
            try:
                d = fetch_one(symbol, day)
                f.write_text(json.dumps(d))
                n_fetched += 1
                print(f"[{i+1}/{total}] {day}: fetched ({n_fetched} new so far, {n_cached} already cached)", flush=True)
                time.sleep(PACE_SECS)
                break
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    n_retried += 1
                    print(f"[{i+1}/{total}] {day}: 429 rate-limited, backing off {BACKOFF_SECS}s (retry #{n_retried})", flush=True)
                    time.sleep(BACKOFF_SECS)
                    continue
                print(f"[{i+1}/{total}] {day}: HTTP error {e.code}, skipping this day", flush=True)
                break
            except Exception as e:
                print(f"[{i+1}/{total}] {day}: error {e}, retrying in {BACKOFF_SECS}s", flush=True)
                time.sleep(BACKOFF_SECS)
                continue

    print(f"\nDONE. {n_cached} were already cached, {n_fetched} newly fetched this run, of {total} total days.")


if __name__ == '__main__':
    run()
