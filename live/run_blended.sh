#!/bin/bash
# Launches the 4 continuous paper-trading bots for the four-strategy blend.
#
# Safety summary (current state as of the last time this was reviewed):
#   fade/trade_fade.py            (Range-Fade Spread)   clientId 42   DRY_RUN=False -- REAL paper orders
#   mom10/trade_mom10.py          (ATR Momentum)        clientId 43   DRY_RUN=False -- REAL paper orders
#   ic/trade_ic.py                (Iron Condor Δ0.15)   clientId 44   DRY_RUN=False -- REAL paper orders
#   credit_spread/trade_ivp_BS.py (Bull Put Spread)     clientId 91   DRY_RUN=False -- REAL paper orders
# All four require TWS/IB Gateway already running and logged into the PAPER
# account on port 7497. Each bot independently refuses to proceed against a
# live account (hard safety checks inside each script, unchanged by this
# launcher) -- this script does not add or bypass any of that.
#
# All four now read TRADING_MODE, DRY_RUN, OWL_TOKEN_FILE, and their own
# *_SCALE/*_SYMBOLS from config.py at the repo root -- a single shared file
# instead of per-launch env vars. Edit config.py and restart (this script
# after stop_blended.sh) to change any of those; nothing hot-reloads into an
# already-running process. The OWL JWT itself lives in owl_token.txt
# alongside config.py (one copy, shared by all 4 bots and every backtest/test
# script under fade/, mom10/, ic/, credit_spread/). If it's missing or
# expired, the affected bot logs a warning and stalls on quotes/signals
# rather than silently falling back to IBKR's slower paper-account market
# data.
#
# trade_ivp_BS.py (Bull Put Spread, 21-DTE holds) lives in credit_spread/ and
# needs a different Python environment (ib_async, not ib_insync) --
# ~/proj/0dte/.venv/bin/python3. It runs forever same as the other three
# (every poll during NYSE hours, idle otherwise) -- it is NOT a run-once
# script despite the long hold time; see its own docstring for details.
#
# Run from the live/ directory: ./run_blended.sh
# Stop everything:              ./stop_blended.sh   (written alongside this)

set -e
cd "$(dirname "$0")"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BULLPUT_PYTHON="$HOME/proj/0dte/.venv/bin/python3"
BULLPUT_SCRIPT="trade_ivp_BS.py"

echo "=== Launching blended paper-trading bots ==="
echo "DRY_RUN status is whatever is currently set in config.py at the repo"
echo "root -- this launcher does not change it. Check the banner each bot"
echo "logs on connect before assuming anything about real vs. dry-run order"
echo "placement."
echo

for pair in fade:trade_fade.py mom10:trade_mom10.py ic:trade_ic.py; do
  dir="${pair%%:*}"
  script="${pair##*:}"
  name="${script%.py}"
  if pgrep -f "[^ ]*/$script$|[^ ]* $script$" > /dev/null; then
    echo "  [$name] already running -- skipping (stop it first if you want a fresh start)"
    continue
  fi
  (cd "$ROOT_DIR/$dir" && nohup python3 "$script" > /dev/null 2>&1 & disown)
  echo "  [$name] started"
done

name="${BULLPUT_SCRIPT%.py}"
if pgrep -f "[^ ]*/$BULLPUT_SCRIPT$|[^ ]* $BULLPUT_SCRIPT$" > /dev/null; then
  echo "  [$name] already running -- skipping (stop it first if you want a fresh start)"
else
  if [ ! -x "$BULLPUT_PYTHON" ]; then
    echo "  [$name] SKIPPED -- interpreter not found at $BULLPUT_PYTHON"
  else
    (cd "$ROOT_DIR/credit_spread" && nohup "$BULLPUT_PYTHON" "$BULLPUT_SCRIPT" > /dev/null 2>&1 & disown)
    echo "  [$name] started"
  fi
fi

echo
sleep 3
echo "=== Status after 3s ==="
for pair in fade:trade_fade.py mom10:trade_mom10.py ic:trade_ic.py credit_spread:"$BULLPUT_SCRIPT"; do
  dir="${pair%%:*}"
  script="${pair##*:}"
  name="${script%.py}"
  pid=$(pgrep -f "[^ ]*/$script$|[^ ]* $script$" | head -1)
  if [ -n "$pid" ]; then
    echo "  [$name] running, pid $pid -- tail -f $ROOT_DIR/$dir/$name.log to watch it"
  else
    echo "  [$name] NOT RUNNING -- check $ROOT_DIR/$dir/$name.log for why"
  fi
done

cat <<'EOF'

---
Note: trade_ivp_BS.py logs to credit_spread/trade_ivp_BS.log and holds
positions for up to 21 DTE -- "not running right now" between entries is
expected, check the log/credit_spread/paper_state.json for its actual
open-position state rather than assuming anything from process status alone.
EOF
