#!/bin/bash
# Daily bot/TWS health check + auto-restart, run via launchd (com.backtest.botcheck, 6:50am daily).
# Deliberately conservative: never tries to launch/log into TWS itself (no GUI automation
# available here), and never blindly restarts trade_ivp_BS.py if its own state file disagrees
# with IB's real reported position -- that exact mismatch caused a real duplicate-position
# incident on 2026-11-25, so an unattended script should flag it rather than guess.

set -u
LIVE_DIR="$HOME/proj/backtest/live"
CS_DIR="$HOME/proj/backtest/credit_spread"
LOG="$HOME/proj/backtest/logs/botcheck.log"
PY39="/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python"
PY_SYS="/usr/bin/python3"
PY_0DTE="$HOME/proj/0dte/.venv/bin/python3"

ts() { date "+%Y-%m-%d %H:%M:%S"; }
log() { echo "$(ts) $*" >> "$LOG"; }

log "=== botcheck run starting ==="

if ! lsof -nP -iTCP:7497 -sTCP:LISTEN >/dev/null 2>&1; then
    log "TWS is NOT listening on 7497 -- cannot restart bots without it. Please open/log into TWS (paper account DUR894608) manually."
    exit 0
fi
log "TWS OK (listening on 7497)."

is_running() { pgrep -f "$1\$" >/dev/null 2>&1; }

# trade_ic.py
if is_running "trade_ic.py"; then
    log "trade_ic.py already running."
else
    log "trade_ic.py NOT running -- restarting."
    ( cd "$LIVE_DIR" && nohup "$PY39" trade_ic.py >> trade_ic.log 2>&1 & disown )
    sleep 8
    is_running "trade_ic.py" && log "trade_ic.py restarted OK." || log "trade_ic.py restart FAILED -- check trade_ic.log."
fi

# trade_mom10.py
if is_running "trade_mom10.py"; then
    log "trade_mom10.py already running."
else
    log "trade_mom10.py NOT running -- restarting."
    ( cd "$LIVE_DIR" && nohup "$PY39" trade_mom10.py >> trade_mom10.log 2>&1 & disown )
    sleep 8
    is_running "trade_mom10.py" && log "trade_mom10.py restarted OK." || log "trade_mom10.py restart FAILED -- check trade_mom10.log."
fi

# trade_fade.py
if is_running "trade_fade.py"; then
    log "trade_fade.py already running."
else
    log "trade_fade.py NOT running -- restarting."
    ( cd "$LIVE_DIR" && nohup "$PY_SYS" trade_fade.py >> trade_fade.log 2>&1 & disown )
    sleep 8
    is_running "trade_fade.py" && log "trade_fade.py restarted OK." || log "trade_fade.py restart FAILED -- check trade_fade.log."
fi

# trade_ivp_BS.py -- extra care: verify paper_state.json agrees with IB's real positions
# before restarting. A mismatch here previously caused a real duplicate-position incident
# (2026-11-25), so an unattended restart should refuse and flag rather than guess.
if is_running "trade_ivp_BS.py"; then
    log "trade_ivp_BS.py already running."
else
    log "trade_ivp_BS.py NOT running -- checking state file against real IB positions before restarting."
    CHECK_OUT=$(cd "$CS_DIR" && "$PY_0DTE" - <<'PYEOF'
import json, sys
from ib_insync import IB, Option

try:
    state = json.load(open('paper_state.json'))
except Exception as e:
    print(f'MISMATCH: could not read paper_state.json ({e})')
    sys.exit(0)

ib = IB()
try:
    ib.connect('127.0.0.1', 7497, clientId=961, timeout=10)
except Exception as e:
    print(f'MISMATCH: could not connect to IB to verify ({e})')
    sys.exit(0)

problems = []
for sym, positions in state.items():
    for pos in positions or []:
        expiry = pos['expiry'].replace('-', '')
        root = pos['root']
        for strike_key, right in (('short_strike', 'P'), ('long_strike', 'P')):
            strike = pos[strike_key]
            held = 0
            for p in ib.positions():
                c = p.contract
                if (c.secType == 'OPT' and c.symbol == root and c.right == right
                        and abs(c.strike - strike) < 0.01 and c.lastTradeDateOrContractMonth == expiry):
                    held = p.position
            expected = pos['contracts'] if strike_key == 'long_strike' else -pos['contracts']
            if abs(held - expected) > 0.01:
                problems.append(f'{sym} {root} {strike}{right} exp {expiry}: state expects {expected}, IB shows {held}')

ib.disconnect()
if problems:
    print('MISMATCH: ' + ' | '.join(problems))
else:
    print('OK')
PYEOF
)
    log "trade_ivp_BS.py state-vs-IB check: $CHECK_OUT"
    if [[ "$CHECK_OUT" == OK* ]]; then
        ( cd "$CS_DIR" && nohup "$PY_0DTE" trade_ivp_BS.py >> trade_ivp_BS.log 2>&1 & disown )
        sleep 8
        is_running "trade_ivp_BS.py" && log "trade_ivp_BS.py restarted OK." || log "trade_ivp_BS.py restart FAILED -- check trade_ivp_BS.log."
    else
        log "trade_ivp_BS.py NOT restarted -- state/position mismatch needs manual review first."
    fi
fi

log "=== botcheck run finished ==="
