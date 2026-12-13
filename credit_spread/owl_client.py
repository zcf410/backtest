"""Thin client for the OWL History Bars API.

Credential lives in owl_token.txt at the repo root, shared by all 4 bots and
their backtests (see config.py). Local sqlite cache so repeated runs during
development don't re-hit the upstream API.
"""
import json
import sqlite3
import sys
import time
import urllib.request
import urllib.parse
import urllib.error
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.resolve().parent))
import config

TOKEN = config.OWL_TOKEN_FILE.read_text().strip()
BASE = "https://owl-336052484516.us-central1.run.app"
CACHE_DB = HERE / "owl_cache.sqlite"


def _cache_con():
    con = sqlite3.connect(CACHE_DB)
    con.execute("""
        CREATE TABLE IF NOT EXISTS bars_cache (
            symbol TEXT, period TEXT, from_d TEXT, to_d TEXT, limit_n INTEGER,
            payload TEXT, fetched_at REAL,
            PRIMARY KEY (symbol, period, from_d, to_d, limit_n)
        )
    """)
    return con


def get_bars(symbol, period="1d", limit=None, from_=None, to=None, retries=3):
    con = _cache_con()
    key = (symbol, period, from_ or "", to or "", limit or 0)
    row = con.execute(
        "SELECT payload FROM bars_cache WHERE symbol=? AND period=? AND from_d=? AND to_d=? AND limit_n=?",
        key,
    ).fetchone()
    if row:
        con.close()
        return json.loads(row[0])

    params = {"symbol": symbol, "period": period}
    if limit is not None:
        params["limit"] = limit
    if from_ is not None:
        params["from"] = from_
    if to is not None:
        params["to"] = to
    url = f"{BASE}/api/v1/user/bars?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})

    last_err = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read())
            con.execute(
                "INSERT OR REPLACE INTO bars_cache VALUES (?,?,?,?,?,?,?)",
                (*key, json.dumps(data), time.time()),
            )
            con.commit()
            con.close()
            return data
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            last_err = f"HTTP {e.code}: {body}"
            if e.code == 404:
                con.close()
                return {"symbol": symbol, "bars": [], "count": 0}
            time.sleep(0.5 * (attempt + 1))
        except Exception as e:
            last_err = str(e)
            time.sleep(0.5 * (attempt + 1))
    con.close()
    raise RuntimeError(f"get_bars failed for {symbol} {period} {from_}..{to}: {last_err}")


if __name__ == "__main__":
    d = get_bars("SPY", period="1d", limit=3)
    print(d)
