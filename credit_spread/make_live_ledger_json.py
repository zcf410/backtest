import json
from pathlib import Path

import pandas as pd

HERE = Path(__file__).parent
LEDGER_FILE = HERE / "paper_trades.csv"
OUT_FILE = HERE / "live_ledger_data.json"

if LEDGER_FILE.exists() and LEDGER_FILE.stat().st_size > 0:
    df = pd.read_csv(LEDGER_FILE)
    df = df[df["exit_date"].notna()] if "exit_date" in df.columns else df.iloc[0:0]
    trades = df.to_dict(orient="records")
else:
    trades = []

OUT_FILE.write_text(json.dumps({"trades": trades}, default=str))
print(f"wrote {len(trades)} trades to {OUT_FILE}")
