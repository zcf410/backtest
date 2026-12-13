#!/bin/bash
# Stops the 4 continuous paper-trading bots started by run_blended.sh.
# Sends SIGTERM (clean shutdown -- each script disconnects from IBKR
# properly in its `finally:` block), not SIGKILL.

for script in trade_fade.py trade_mom10.py trade_ic.py trade_ivp_BS.py; do
  name="${script%.py}"
  pid=$(pgrep -f "[^ ]*/$script$|[^ ]* $script$" | head -1)
  if [ -z "$pid" ]; then
    echo "  [$name] not running"
    continue
  fi
  kill -TERM "$pid"
  echo "  [$name] sent SIGTERM to pid $pid"
done
