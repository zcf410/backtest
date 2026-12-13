#!/bin/bash
# Tails all 4 continuous paper-trading bot logs together, interleaved by
# arrival, each line prefixed with its source. Ctrl-C to stop watching
# (does not stop the bots themselves -- use stop_blended.sh for that).
cd "$(dirname "$0")/.."
tail -n 20 -f fade/trade_fade.log mom10/trade_mom10.log ic/trade_ic.log credit_spread/trade_ivp_BS.log
