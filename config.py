"""
Shared configuration for the 4 live/paper trading bots --
fade/trade_fade.py, mom10/trade_mom10.py, ic/trade_ic.py,
credit_spread/trade_ivp_BS.py -- and their backtests/test scripts.

Single source of truth: edit the values below instead of exporting env vars
before launch. Nothing here hot-reloads into an already-running process --
changing TRADING_MODE/DRY_RUN/a *_SCALE/*_SYMBOLS requires restarting the
affected bot (live/stop_blended.sh then live/run_blended.sh).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Single OWL JWT shared by all 4 bots and every backtest/test script --
# re-issue at the OWL /developer page and overwrite this file in place.
OWL_TOKEN_FILE = ROOT / 'owl_token.txt'

# The one switch for going live on any bot: 'paper' or 'live'. Each bot
# still independently refuses to proceed if the connected account doesn't
# match (bidirectional safety check, unchanged by this file).
TRADING_MODE = 'live'

# Independent gate on top of TRADING_MODE -- real orders need DRY_RUN=False
# AND TRADING_MODE matching the account actually connected.
DRY_RUN = False

# Per-strategy sizing multipliers (Calmar-optimal weights from
# report_blended's scaling grid search; equal-weight would be all 1.0).
#FADE_SCALE = 1.5
#MOM10_SCALE = 0.5
#IC_SCALE = 1.0
#BULLPUT_SCALE = 1.5

# Per-strategy traded symbols (comma-separated string, same parsing each
# bot already did on its old env var).
FADE_SYMBOLS = 'SPX'
MOM10_SYMBOLS = 'SPX'
IC_SYMBOLS = 'SPX'
BULLPUT_SYMBOLS = 'SPX'

# trade_ivp_BS.py only: max concurrent open positions.
BULLPUT_MAX_CONCURRENT = 3
