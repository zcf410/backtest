"""
Live (paper) execution of the delta-0.10 iron condor strategy (the "IC Delta
0.10" variant -- deliberately more conservative than ic_report.html's main
delta-0.15 strategy; see ic_delta010/ic_delta010_report.html for the
backtest and the stability-vs-peak-return trade-off this trades for):

  Strikes:  Short call & short put each at the strike nearest 0.10 delta.
            Quotes AND greeks come from OWL's /options/chain snapshot (spot +
            per-strike bid/ask/mid/last/IV/delta in one call) -- this solves
            the paper account's missing real-time OPRA entitlement, since
            OWL is an independent data source from IBKR. If OWL's delta for
            a strike is null (seen after-hours / thin coverage), falls back
            to a local Black-Scholes solve from OWL's mid/last price.
            Long legs (protection) bought further out: SPX 50pt, QQQ 10pt.
  Entry:    QQQ: always 10:00 ET.
            SPX: 10:00 ET, gated on OWL's real open-interest-weighted
            /gex_oi signal -- if not positive, recheck every 30 min (10:30,
            11:00, 11:30, 12:00); skip the day entirely if never positive by
            12:00. The filter is unconditional -- no bypass. (A range-bound-
            day fallback that could enter without GEX confirming was tried
            2026-11-10..19 and reverted: it entered SPX on 2026-11-19 with
            GEX reading negative at all three morning checkpoints, which is
            exactly the case this filter exists to block. GEX positive is
            the only thing that gates SPX entry now.)
  Exit:     Flatten when combined cost-to-close <= $0.01 (full decay), else
            ~2 min before 16:00 ET close. No stop-loss (tested in backtest;
            it hurts profit factor and total $).
  Sizing:   1 contract per symbol (backtest baseline; no sizing optimization
            applied here).

Safety:
  - TRADING_MODE (env var, 'paper' default or 'live') picks the TWS port (7497/7496) and is
    checked against the actual connected account in BOTH directions in connect() -- paper
    mode refuses anything but a "D..." account, live mode refuses a "D..." account. DRY_RUN
    is a separate, independent gate on top of that -- TRADING_MODE=live alone never places
    an order; DRY_RUN=False is still required too. Both together place real live orders.
  - DRY_RUN = False: entries and exits are submitted as real (paper or live, per
    TRADING_MODE) IBKR orders. Flip to True to fall back to print-only signal logging with
    no orders, same as before.
  - OWL_TOKEN is the user's own personal API token for their own OWL
    instance -- read from owl_token.txt (same file trade_fade.py uses,
    re-read on every call so a refreshed token works without a restart),
    or from the OWL_TOKEN env var if that file is missing.
  - IBKR contracts are still used for order placement itself (OWL has no
    brokerage execution); OWL is the quote/greeks/GEX source only.

Two separate logs:
  - ic_trades_log.jsonl: every signal the strategy generated (quoted net
    credit / theoretical exit), regardless of whether the order filled.
  - ic_live_ledger.jsonl: only REALIZED fills, with actual fill prices from
    IBKR, in the same column shape as the backtest report's trade ledger
    (day, symbol, spot, EM%, strikes, net_credit, pnl_dollar, pnl_pct, exit).

Run: python3 trade_ic.py   (foreground; logs to stdout and trade_ic.log; reads
     owl_token.txt alongside this file, or OWL_TOKEN env var as a fallback)
     Set IC_SYMBOLS (comma-separated, default "SPX,QQQ") to trade a different
     set -- each symbol needs an entry in WIDTH/CONTRACTS/USE_GEX/
     TRADING_CLASS/EXCHANGE below first (validated at startup, fails loudly
     if missing rather than guessing).
"""
import json
import logging
import math
import os
import sys
import time as pytime
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from ib_insync import IB, Index, Stock, Option, Bag, ComboLeg, LimitOrder, MarketOrder

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
# TRADING_MODE is the one switch for going live: edit config.py at the repo root
# (shared by all 4 bots) and restart. It picks the
# TWS port (7497 paper / 7496 live) and is checked against the actual connected account in
# BOTH directions in connect() -- paper mode refuses anything but a "D..." account, live mode
# refuses a "D..." account, so a stale/misconfigured TRADING_MODE fails loudly instead of
# silently running against the wrong book. DRY_RUN stays separate and independent: TRADING_MODE
# =live alone never places an order, DRY_RUN=False is still required on top of it.
#
# NOTE on data sourcing: unlike trade_fade.py/trade_mom10.py, this bot has no IBKR-native
# equivalent for owl_chain()'s full strike-by-strike chain + GEX computation -- that would need
# building IBKR chain/OI/IV fetching from scratch, not just flipping a switch, and getting the
# strike selection or GEX math subtly wrong is a bigger live-trading risk than the OWL dependency
# itself. So TRADING_MODE=live still uses OWL for chain/GEX data (same as paper); only the order
# placement and the account/port selection change with the mode. Revisit this if OWL coverage of
# live-account/live-market quotes ever becomes the weaker link instead.
TRADING_MODE = config.TRADING_MODE.strip().lower()
if TRADING_MODE not in ('paper', 'live'):
    raise SystemExit(f"TRADING_MODE must be 'paper' or 'live', got {TRADING_MODE!r}")

# DRY_RUN is independently configurable, same as TRADING_MODE -- edit config.py and restart.
DRY_RUN = bool(config.DRY_RUN)
HOST = '127.0.0.1'
PORT = 7496 if TRADING_MODE == 'live' else 7497   # 7497 = TWS paper port, 7496 = TWS live port.
CLIENT_ID = 44                  # distinct from trade_fade.py (42), trade_mom10.py (43), credit_spread/paper_trade.py (91)
ORDER_REF = 'ic'                # tags every order this bot places -- see trade_mom10.py's ORDER_REF for why:
                                 # same account runs multiple strategies on the same SPX/QQQ 0DTE universe,
                                 # so anything doing its own position reconciliation needs orderRef to tell
                                 # whose fill is whose.
OVERLAY_ORDER_REF = 'ic_overlay'      # distinct orderRef for the 13:00 overlay sleeve (below) -- same
                                        # account/clientId as the main sleeve, but its own fills must be
                                        # tellable apart from the main sleeve's, not just from other bots'.
OVERLAY_ENTRY_TIME = dtime(13, 0)      # the "IC Combined" backtest's Sleeve B: single-side 2-leg credit
                                        # spread, direction by spot-vs-09:30-open, same delta/width/exit
                                        # as the main sleeve. See ic_combined/ic_combined_report.html.
# Per-strategy sizing multiplier -- set IC_SCALE in config.py (repo root) to scale this
# strategy's position size up or down relative to its normal 1-contract-per-symbol sizing without
# touching code. 1.0 = unchanged, 0.5 = half size (still floors to 1 if > 0), 0 = scaled off entirely.
# See config.py for how this is set across all 4 bots at once.
SCALE_MULT = float(getattr(config, 'IC_SCALE', 1.0))

OWL_BASE = 'https://owl-336052484516.us-central1.run.app'
OWL_TOKEN_FILE = config.OWL_TOKEN_FILE   # shared by all 4 bots -- see config.py at repo root

# Which symbols this bot trades -- set IC_SYMBOLS in config.py (comma-separated) to
# override, e.g. 'SPX' to run SPX only. Defaults to both.
# Each symbol must have an entry in WIDTH/CONTRACTS/USE_GEX/TRADING_CLASS/EXCHANGE
# below -- validated at startup (see main()) rather than silently falling back to
# an unvalidated guess for a symbol this strategy hasn't been backtested on.
SYMBOLS = [s.strip().upper() for s in config.IC_SYMBOLS.split(',') if s.strip()]

NY = ZoneInfo('America/New_York')
TARGET_DELTA = 0.10           # was 0.15 -- see scratch/ic_delta010_fixed.py / the "IC Delta 0.10"
                               # report: lower total $ but far more stable year-over-year annualized
                               # return (SPX 2024-25: 819%/yr, 2025-26: 268%/yr at 0.15 vs 386%/yr ->
                               # 358%/yr at 0.10) -- a deliberate stability-over-peak-return trade-off,
                               # not a strict improvement.
WIDTH = {'SPX': 50.0, 'QQQ': 10.0}
CONTRACTS = {'SPX': 1, 'QQQ': 1}
USE_GEX = {'SPX': True, 'QQQ': False}
OVERLAY_USE_GEX = {'SPX': False, 'QQQ': False}  # 13:00 overlay sleeve only -- separate from the main
                                                  # sleeve's USE_GEX. Backtest (scratch/ic_spx_nogex_overlay_delta010.csv)
                                                  # showed the overlay's GEX gate was a net drag at delta 0.10:
                                                  # combined (main+overlay) SPX sum$ +$48,403 (GEX-filtered) vs
                                                  # +$64,138 (no-GEX), PF 1.56 vs 1.58, worst day -$7,644 vs -$7,971.
                                                  # Main sleeve's GEX gate (USE_GEX) is unchanged/still on.
TRADING_CLASS = {'SPX': 'SPXW', 'QQQ': 'QQQ'}   # IBKR option tradingClass per symbol
EXCHANGE = {'SPX': 'CBOE', 'QQQ': 'SMART'}      # IBKR option routing exchange per symbol
GEX_CHECKPOINTS = [dtime(10, 30), dtime(11, 0), dtime(11, 30), dtime(12, 0), dtime(12, 30)]
                                                 # shifted 30min later (2026-12-11): full-history
                                                 # real-GEX backtest of this exact checkpoint-escalation
                                                 # logic, anchored at 10:30 instead of 10:00, showed SPX
                                                 # strictly better on every metric (n=375 vs 402, win
                                                 # 91.7% vs 88.3%, sum$ $62,336 vs $55,986, worst -$4,547
                                                 # vs -$4,718, PF 3.23 vs 2.24) -- see
                                                 # scratch/sweep_1030_escalation_realgex.py.
RISK_FREE = 0.045
ZERO_OUT_THRESH = 0.01
STALE_EXIT_SECS = 180   # give up retrying a resting exit order after this long if the combo
                         # is still ~0 to close (see check_exit's stale-order branch)
EOD_FLATTEN_TIME = dtime(15, 55)  # was 15:58 (too little buffer before MARKET_CLOSE to absorb
                                   # an Error 10349), then 15:45 (2026-12-04, more conservative
                                   # than needed); moved back to 15:55 (2026-12-08) for 5min of
                                   # real exit-order buffer instead of 15.
MARKET_CLOSE = dtime(16, 0)       # MARKET_CLOSE
                                   # false-cancel retry cycle while the exchange is still open.
                                   # Once past MARKET_CLOSE the main loop stops calling
                                   # check_exit for the rest of the day (see `if not
                                   # is_market_hours` below), so a flatten that misses this
                                   # window just sits unmanaged until expiration. Confirmed
                                   # live 2026-11-16: both QQQ's and SPX's EOD flatten fired at
                                   # 15:58, hit the false-cancel, and never got a real retry
                                   # chance before the loop went idle at 16:00.
POLL_SECS = 20
IDLE_POLL_SECS = 300            # how often to check in while outside market hours
RECONNECT_WAIT_SECS = 60        # backoff between reconnect attempts if TWS drops or isn't reachable
FILL_POLL_TIMEOUT = 90          # seconds to actively wait for a submitted order to fill before moving on
ENTRY_RETRY_MAX = 9             # extra attempts after the first unfilled try (total up to 10 submissions) --
                                 # raised from 2 (2026-12-15) after the overlay gave up after only 3 tries
                                 # on a fast-moving day (SPX -70pts intraday) and never got filled
ENTRY_RETRY_CONCESSION = 0.05   # credit given up per retry to improve fill odds (per-contract option price)
ENTRY_RECONNECT_RETRY_MAX = 2   # extra reconnect-and-resubmit cycles after the normal retries above are all
                                 # exhausted (total up to 3 more submissions, each on a freshly reconnected
                                 # session) -- see _enter_2leg_with_retry's stuck-order (Error 10147) fallback.
                                 # A single reconnect wasn't assumed enough: today's failure repeated
                                 # identically 3 times on the SAME connection, so there's no reason to expect
                                 # exactly one fresh connection is guaranteed to clear it either.
CHAIN_RANGE_PCT = 4             # OWL chain strike window, % of spot either side (covers delta-0.10 + 50pt width)
STATUS_FILE = Path(__file__).parent / 'ic_status.json'
TRADES_LOG_FILE = Path(__file__).parent / 'ic_trades_log.jsonl'
LIVE_LEDGER_FILE = Path(__file__).parent / 'ic_live_ledger.jsonl'

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[logging.FileHandler('trade_ic.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('ic')

# ib_insync logs every account-wide position/portfolio push TWS broadcasts to
# ALL connected API clients (including updates from other bots sharing this
# paper account) at INFO level by default -- this script never reads that
# data (see module docstring / safety notes), it's pure noise here. Quiet it
# down to WARNING so trade_ic.log only shows what this script actually does.
logging.getLogger('ib_insync').setLevel(logging.WARNING)
logging.getLogger('ib_insync.wrapper').setLevel(logging.WARNING)
logging.getLogger('ib_insync.client').setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Black-Scholes fallback (only used when OWL's own delta/iv come back null,
# e.g. after-hours or thin coverage)
# ---------------------------------------------------------------------------
def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(S, K, T, r, sigma, right):
    if T <= 0 or sigma <= 0:
        return max(S - K, 0.0) if right == 'C' else max(K - S, 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if right == 'C':
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def bs_delta(S, K, T, r, sigma, right):
    if T <= 0 or sigma <= 0:
        return (1.0 if S > K else 0.0) if right == 'C' else (-1.0 if S < K else 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    return _norm_cdf(d1) if right == 'C' else _norm_cdf(d1) - 1.0


def implied_vol(price, S, K, T, r, right):
    intrinsic = max(S - K, 0.0) if right == 'C' else max(K - S, 0.0)
    if price <= intrinsic + 1e-6 or T <= 0:
        return None
    lo, hi = 1e-4, 6.0
    f_lo = bs_price(S, K, T, r, lo, right) - price
    f_hi = bs_price(S, K, T, r, hi, right) - price
    if f_lo * f_hi > 0:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        f_mid = bs_price(S, K, T, r, mid, right) - price
        if abs(f_mid) < 1e-6:
            return mid
        if f_lo * f_mid <= 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
@dataclass
class DayState:
    entry_time: datetime = None
    spot_at_entry: float = None
    em_pct: float = None
    gex_last_value: float = None
    gex_last_checked: str = None
    gex_checkpoint_idx: int = 0
    gex_cleared: bool = False
    gex_catchup: bool = False     # True if a late start/outage forced skipping straight past one
                                   # or more stale checkpoints instead of querying each one -- see
                                   # check_gex_and_maybe_enter
    day_skipped: bool = False
    day_resolved: bool = False
    entered: bool = False               # entry order submitted (may still be unfilled)
    entry_filled: bool = False
    position: dict = field(default_factory=dict)
    closed: bool = False                # exit order submitted
    exit_filled: bool = False
    last_underlying: float = None
    notes: list = field(default_factory=list)
    open_spot: float = None             # overlay sleeve only -- 09:30 open proxy, used to pick side


def add_note(state: DayState, msg: str, max_len=16):
    state.notes.append((now_ny().strftime('%H:%M:%S'), msg))
    if len(state.notes) > max_len:
        state.notes.pop(0)


def now_ny():
    return datetime.now(NY)


# ---------------------------------------------------------------------------
# IBKR connection -- hard paper-only check, since real orders are placed below
# ---------------------------------------------------------------------------
def connect():
    ib = IB()
    ib.connect(HOST, PORT, clientId=CLIENT_ID, readonly=False)
    accounts = ib.managedAccounts()
    log.info(f'Connected. Managed accounts: {accounts}')
    is_paper = bool(accounts) and all(a.startswith('D') for a in accounts)

    # Bidirectional: TRADING_MODE declares intent, the actual connected account must match
    # it in EITHER direction, so a stale/misconfigured TRADING_MODE fails loudly instead of
    # silently running against the wrong book.
    if TRADING_MODE == 'paper' and not is_paper:
        ib.disconnect()
        raise SystemExit(
            f'SAFETY ABORT: TRADING_MODE=paper but account(s) {accounts} do not look like '
            f'IBKR paper accounts (expected all to start with "D"). Refusing to proceed -- '
            f'this script places real orders.'
        )
    if TRADING_MODE == 'live' and is_paper:
        ib.disconnect()
        raise SystemExit(
            f'SAFETY ABORT: TRADING_MODE=live but account(s) {accounts} look like a paper '
            f'account (starts with "D"). Refusing to proceed -- either TRADING_MODE or the '
            f'TWS session you connected to is misconfigured.'
        )
    if TRADING_MODE == 'paper':
        log.info('Paper-account check passed.')
        ib.reqMarketDataType(3)  # delayed fallback; quotes mainly come from OWL anyway
    else:
        log.warning('=' * 70)
        log.warning(f'LIVE ACCOUNT CONNECTED: {accounts}  (TRADING_MODE=live)')
        log.warning(f'DRY_RUN={DRY_RUN}  -- {"no orders will be placed" if DRY_RUN else "REAL ORDERS WILL BE PLACED"}')
        log.warning('=' * 70)
        ib.reqMarketDataType(1)  # live account: real entitlements (order placement only --
                                  # chain/GEX data still comes from OWL, see the TRADING_MODE note above)
        log.info('Market data type set to live (1).')
    return ib, accounts[0]


def _reconnect_ib(ib):
    """Disconnect and reconnect the SAME IB() instance in place (every other reference to
    `ib` elsewhere in the bot stays valid -- this does not create a new object). Last-resort
    mitigation for the Error-10147/permId-stuck-at-0 pattern seen 2026-12-04 (an order never
    reaches the exchange -- permId stays 0, status stuck at PendingSubmit -- so every
    subsequent cancelOrder on it fails with "OrderId ... that needs to be cancelled is not
    found"). On that day, a different clientId's combo order using one of the same conIds
    filled normally 40 minutes later, and this same clientId's own overlay-sleeve order
    filled normally 20 minutes later too -- so whatever broke was transient and connection-
    scoped, not a problem with the contracts, the order construction, or this clientId
    generally. A forced reconnect is the cheap thing left to try before giving up for the
    day entirely. Does not repeat connect()'s paper/live account-prefix safety check since
    HOST/PORT/CLIENT_ID are unchanged constants -- only market-data-type is re-armed."""
    try:
        ib.disconnect()
    except Exception:
        pass
    ib.sleep(1)
    ib.connect(HOST, PORT, clientId=CLIENT_ID, readonly=False)
    ib.reqMarketDataType(1 if TRADING_MODE == 'live' else 3)
    log.warning(f'Reconnected to TWS (clientId={CLIENT_ID}) after a stuck-order (Error 10147-style) mitigation attempt.')


def underlying_contract(ib, symbol):
    c = Index('SPX', 'CBOE', 'USD') if symbol == 'SPX' else Stock('QQQ', 'SMART', 'USD')
    ib.qualifyContracts(c)
    return c


def build_option(symbol, trading_class, expiry, strike, right):
    return Option(symbol, expiry, strike, right, EXCHANGE[symbol], tradingClass=trading_class, currency='USD', multiplier='100')


# ---------------------------------------------------------------------------
# OWL: chain snapshot (spot + per-strike bid/ask/mid/last/iv/delta) and GEX
# ---------------------------------------------------------------------------
def get_owl_token():
    """Re-read on every call so a refreshed token file works without a restart."""
    if OWL_TOKEN_FILE.exists():
        token = OWL_TOKEN_FILE.read_text().strip()
        if token:
            return token
    return os.environ.get('OWL_TOKEN', '')


def owl_get(path, params):
    token = get_owl_token()
    if not token:
        log.error(f'OWL token not set (checked {OWL_TOKEN_FILE} and OWL_TOKEN env var) -- cannot call {path}.')
        return None
    try:
        r = requests.get(f'{OWL_BASE}{path}', params=params,
                          headers={'Authorization': f'Bearer {token}'}, timeout=15)
        if r.status_code != 200:
            log.warning(f'OWL {path} returned {r.status_code}: {r.text[:200]}')
            return None
        return r.json()
    except requests.RequestException as e:
        log.warning(f'OWL {path} request failed: {e}')
        return None


def owl_chain(underlying, option_type=None):
    params = {'underlying': underlying, 'range_pct': CHAIN_RANGE_PCT}
    if option_type:
        params['type'] = option_type
    return owl_get('/api/v1/user/options/chain', params)


def owl_gex_oi(underlying):
    return owl_get('/api/v1/user/options/gex_oi', {'underlying': underlying, 'n': 3})


def owl_gex_walls(underlying):
    """/gex_walls returns the WHOLE trading day's 3-min-bar GEX series so far (not
    a single point-in-time reading like gex_oi) -- volume-weighted dealer gamma,
    BS gamma with sigma fixed at 0.20 (not IV-solved), same methodology as the
    historical owl_gex_cache_20261128 cache this was validated against. Querying
    with no 'day' param defaults to today; OWL's own rate-limit message confirms
    "today" queries are free/unlimited (the 20-new-days/hour cap only applies to
    already-expired historical dates), so polling this once per checkpoint all
    day is fine. Full-history backtest (ic_delta010_realgex.py) showed this is a
    materially better signal than gex_oi/the old volume-proxy: switching just
    this entry gate moved SPX sum$ from $37,494 to $55,839 (+49%) and PF from
    1.52 to 2.24 -- see scratch/ic_full_history_realgex_monitor.py."""
    return owl_get('/api/v1/user/options/gex_walls', {'underlying': underlying, 't': '10:00'})


def gex_walls_net_at(data, checkpoint_time):
    """Pick the row nearest `checkpoint_time` (a datetime.time) from a gex_walls
    response's 'rows' list (each row's 't' is an 'HH:MM' string) and return its
    'net'. Since checkpoints and bars are both 3-min-aligned starting 09:30, the
    nearest row at/after a checkpoint time is normally that exact minute."""
    rows = (data or {}).get('rows')
    if not rows:
        return None
    target_min = checkpoint_time.hour * 60 + checkpoint_time.minute

    def row_min(row):
        hh, mm = row['t'].split(':')
        return int(hh) * 60 + int(mm)
    best = min(rows, key=lambda r: abs(row_min(r) - target_min))
    return best.get('net')


def check_gex_and_maybe_enter(state: DayState, symbol):
    """Advance through GEX_CHECKPOINTS one at a time as real clock time reaches
    each of them, querying OWL at most once per checkpoint. Returns True once
    a checkpoint comes back GEX-positive (sticky after that). Unconditional --
    no bypass; see module docstring for why a range-bound-day fallback that
    could skip this check was tried and reverted.

    Catch-up case: a late/delayed start (or an outage spanning multiple
    checkpoints) can mean the clock is already past more than one remaining
    checkpoint the first time this runs. This jump-to-latest-reached-checkpoint
    behavior was written when the GEX source was gex_oi, a real-time-only query
    with no historical lookup (so querying each missed checkpoint in turn would
    just ask "what is GEX right now" several times in a row, not get five truly
    separate readings). Now that the source is gex_walls (see owl_gex_walls --
    it returns the whole day's 3-min bars so far, so a genuinely historical
    value IS available for each skipped checkpoint), this jump is no longer
    strictly necessary, but is kept as-is since it's still correct (the
    "latest reached" checkpoint's gex_walls_net_at() value is the real reading
    for that exact minute, not an approximation) and changing the stepping
    logic itself is out of scope for the gex_oi->gex_walls data-source swap."""
    if not USE_GEX[symbol]:
        return True
    if state.gex_cleared:
        return True
    if state.gex_checkpoint_idx >= len(GEX_CHECKPOINTS):
        return False
    t = now_ny()

    reached_idx = state.gex_checkpoint_idx
    while reached_idx + 1 < len(GEX_CHECKPOINTS) and t.time() >= GEX_CHECKPOINTS[reached_idx + 1]:
        reached_idx += 1
    if reached_idx > state.gex_checkpoint_idx:
        skipped = [c.strftime('%H:%M') for c in GEX_CHECKPOINTS[state.gex_checkpoint_idx:reached_idx]]
        state.gex_catchup = True
        msg = (f'CATCH-UP MODE: clock ({t.strftime("%H:%M:%S")}) is already past checkpoint(s) '
               f'{skipped} -- OWL gex_oi has no historical lookup, so skipping those queries '
               f'(they would only repeat the current reading) and jumping straight to the '
               f'{GEX_CHECKPOINTS[reached_idx].strftime("%H:%M")} checkpoint.')
        log.warning(f'{symbol}: {msg}')
        add_note(state, msg)
        state.gex_checkpoint_idx = reached_idx

    cp = GEX_CHECKPOINTS[state.gex_checkpoint_idx]
    if t.time() < cp:
        return False

    data = owl_gex_walls(symbol)
    if data is None:
        # add_note() only writes to the in-memory status JSON, not trade_ic.log -- these GEX
        # checkpoint decisions used to be invisible to a plain `grep trade_ic.log` audit
        # (confirmed live 2026-11-25: looked like the catch-up logic never actually ran a
        # second time, when it had -- the result just never reached the log file). Mirror
        # every branch here into log.info/log.warning too.
        msg = f'{symbol}: OWL gex_walls unavailable at {cp.strftime("%H:%M")} checkpoint; will retry next poll.'
        log.warning(msg)
        add_note(state, msg)
        return False  # transient failure -- retry this same checkpoint, don't advance

    net = gex_walls_net_at(data, cp)
    state.gex_last_value = net
    state.gex_last_checked = t.strftime('%H:%M:%S')
    state.gex_checkpoint_idx += 1

    if net is not None and net > 0:
        state.gex_cleared = True
        msg = f'{symbol}: GEX positive ({net:.2f}) at {cp.strftime("%H:%M")} checkpoint -- entering.'
        log.info(msg)
        add_note(state, msg)
        return True

    msg = f'{symbol}: GEX={net} at {cp.strftime("%H:%M")} checkpoint -- still not positive.'
    log.info(msg)
    add_note(state, msg)
    if state.gex_checkpoint_idx >= len(GEX_CHECKPOINTS):
        state.day_skipped = True
        state.day_resolved = True
        msg = f'{symbol}: GEX never turned positive by {GEX_CHECKPOINTS[-1].strftime("%H:%M")} -- skipping today.'
        log.warning(msg)
        add_note(state, msg)
    return False


# ---------------------------------------------------------------------------
# Strike/quote selection from an OWL chain snapshot
# ---------------------------------------------------------------------------
def contract_price(c):
    """Best-available single price: prefer mid (if both sides quoted), else last/day_close."""
    if c.get('bid') and c.get('ask') and c['bid'] > 0 and c['ask'] > 0:
        return (c['bid'] + c['ask']) / 2
    if c.get('mid'):
        return c['mid']
    if c.get('last'):
        return c['last']
    return c.get('day_close')


def ibkr_live_net_credit(ib, leg_pairs, wait_secs=2.0):
    """Conservative (sell-at-bid, buy-at-ask) net credit computed from LIVE IBKR quotes for
    already-qualified (real conId) contracts, used to re-price the order right before
    submission instead of trusting OWL's chain snapshot for the final number. Confirmed live
    2026-12-16: OWL quoted this exact condor at $1.90 credit while the real IBKR market was
    ~$3.50 -- a big enough gap that TWS's own price-reasonability check (Error 202, "limit
    price at or more aggressive than X... closer to the current market price of Y") rejected
    every single retry attempt (10 concessions down to $1.35, plus 2 reconnect-retries, all
    cancelled within ~1s of submission -- see the exported TWS log from that day). OWL stays
    the source of truth for STRIKE SELECTION (delta/IV, no clean IBKR-native equivalent), but
    the actual order price now comes from here whenever IBKR has a live two-sided quote on
    every leg; if any leg's bid/ask isn't available, returns None and the caller falls back to
    the OWL-derived credit (same behavior as before this fix -- never blocks entry outright
    over a live-quote hiccup).
    leg_pairs: list of (short_contract, long_contract) tuples, e.g. one pair per side of a
    condor, or a single pair for a 2-leg vertical."""
    tickers = [(ib.reqMktData(s, '', False, False), ib.reqMktData(l, '', False, False)) for s, l in leg_pairs]
    ib.sleep(wait_secs)
    total, ok = 0.0, True
    for s_t, l_t in tickers:
        s_bid = s_t.bid if s_t.bid == s_t.bid and s_t.bid > 0 else None
        l_ask = l_t.ask if l_t.ask == l_t.ask and l_t.ask > 0 else None
        if s_bid is None or l_ask is None:
            ok = False
        else:
            total += (s_bid - l_ask)
    for s_t, l_t in tickers:
        try:
            ib.cancelMktData(s_t.contract)
            ib.cancelMktData(l_t.contract)
        except Exception:
            pass
    return round(total, 2) if ok else None


def contract_delta(c, spot, T, right):
    if c.get('delta') is not None:
        return c['delta']
    price = contract_price(c)
    if not price:
        return None
    iv = c.get('iv') or implied_vol(price, spot, c['strike'], T, RISK_FREE, right)
    if iv is None:
        return None
    if iv > 1.5:  # OWL likely reports iv as a percent (e.g. 18.5), BS formulas want a fraction
        iv = iv / 100
    return bs_delta(spot, c['strike'], T, RISK_FREE, iv, right)


def pick_delta_strike(contracts, spot, T, right, target=TARGET_DELTA):
    side_contracts = [c for c in contracts if (c['strike'] > spot if right == 'C' else c['strike'] < spot)]
    best, best_diff = None, None
    for c in side_contracts:
        delta = contract_delta(c, spot, T, right)
        if delta is None:
            continue
        diff = abs(abs(delta) - target)
        if best_diff is None or diff < best_diff:
            best_diff, best = diff, c
    return best


def pick_nearest_strike(contracts, target_strike):
    return min(contracts, key=lambda c: abs(c['strike'] - target_strike))


def find_atm(contracts, spot):
    return min(contracts, key=lambda c: abs(c['strike'] - spot))


# ---------------------------------------------------------------------------
# Order placement + fill tracking
# ---------------------------------------------------------------------------
def round_to_tick(price):
    """US listed equity/index options trade in $0.05 increments below $3.00 and $0.10 at/above
    it (SPX/SPXW included) -- a raw 2-decimal round can land on an invalid tick. THIS is the
    real, confirmed root cause of the Error 10147 ("OrderId X that needs to be cancelled is not
    found") mystery that looked for days like a liquidity/clientId/TWS-precautionary-setting
    issue: TWS's exported server-side logs (2026-12-07) show every single stuck order actually
    got rejected immediately at the combo-validation stage with Error 110 ("The price does not
    conform to the minimum price variation for this contract") -- our own error-event handling
    never surfaced Error 110 to the log, so the local orderStatus just sat stale at
    'PendingSubmit' for the full 90s timeout, and cancelOrder() on an already-dead order is what
    produced the (real but secondary) 10147. Call-spread credits happened to land on a nickel by
    coincidence and filled; put-spread credits were consistently 2 cents off a nickel and never
    had a chance. credit_spread/trade_ivp_BS.py hit this exact same bug on 2026-11-24 and fixed
    it with this identical helper -- it was simply missed here when the legged entry was added."""
    tick = 0.10 if abs(price) >= 3 else 0.05
    return round(round(price / tick) * tick, 2)


def submit_entry_order(ib, legs, qty, net_credit):
    combo = Bag(symbol=legs['short_call'].symbol, exchange=legs['short_call'].exchange, currency='USD')
    combo.comboLegs = [
        ComboLeg(conId=legs['short_call'].conId, ratio=1, action='SELL', exchange=legs['short_call'].exchange),
        ComboLeg(conId=legs['long_call'].conId, ratio=1, action='BUY', exchange=legs['long_call'].exchange),
        ComboLeg(conId=legs['short_put'].conId, ratio=1, action='SELL', exchange=legs['short_put'].exchange),
        ComboLeg(conId=legs['long_put'].conId, ratio=1, action='BUY', exchange=legs['long_put'].exchange),
    ]
    # Combo parent order convention (confirmed working for credit_spread/ivp_bull_spread.py
    # on this same account, 2026-11-06): action is ALWAYS 'BUY' for a combo order -- the
    # ComboLegs above already carry the real SELL/BUY direction per leg. The price sign is
    # what encodes credit vs debit: negative = you're paid (credit), positive = you pay
    # (debit). The previous 'SELL' + positive-price form is what triggered Error 201
    # ("riskless combination orders are not allowed") -- it misrepresents a credit entry as
    # a debit purchase to IBKR's risk engine.
    order = LimitOrder('BUY', qty, round(-net_credit, 2))
    order.tif = 'DAY'   # explicit -- an unset TIF lets TWS's account-level order preset silently
                         # override it on this combo, which surfaces as Error 10349 and an outright
                         # cancel rather than a benign log line. credit_spread/trade_ivp_BS.py sets
                         # this explicitly on the same account and has never hit the error.
    order.orderRef = ORDER_REF
    trade = ib.placeOrder(combo, order)
    return trade


def submit_exit_order(ib, legs, qty):
    combo = Bag(symbol=legs['short_call'].symbol, exchange=legs['short_call'].exchange, currency='USD')
    combo.comboLegs = [
        ComboLeg(conId=legs['short_call'].conId, ratio=1, action='BUY', exchange=legs['short_call'].exchange),
        ComboLeg(conId=legs['long_call'].conId, ratio=1, action='SELL', exchange=legs['long_call'].exchange),
        ComboLeg(conId=legs['short_put'].conId, ratio=1, action='BUY', exchange=legs['short_put'].exchange),
        ComboLeg(conId=legs['long_put'].conId, ratio=1, action='SELL', exchange=legs['long_put'].exchange),
    ]
    order = MarketOrder('BUY', qty)
    order.tif = 'DAY'   # see submit_entry_order -- same Error-10349 exposure on an unset TIF
    order.orderRef = ORDER_REF
    trade = ib.placeOrder(combo, order)
    return trade


# ---------------------------------------------------------------------------
# Overlay sleeve (13:00 single-side 2-leg spread) -- order placement
# ---------------------------------------------------------------------------
def submit_entry_order_2leg(ib, legs, qty, net_credit):
    combo = Bag(symbol=legs['short'].symbol, exchange=legs['short'].exchange, currency='USD')
    combo.comboLegs = [
        ComboLeg(conId=legs['short'].conId, ratio=1, action='SELL', exchange=legs['short'].exchange),
        ComboLeg(conId=legs['long'].conId, ratio=1, action='BUY', exchange=legs['long'].exchange),
    ]
    order = LimitOrder('BUY', qty, round(-net_credit, 2))   # same credit/debit sign convention as
    order.tif = 'DAY'                                        # submit_entry_order -- see its comment
    order.orderRef = OVERLAY_ORDER_REF
    trade = ib.placeOrder(combo, order)
    return trade


def submit_exit_order_2leg(ib, legs, qty):
    combo = Bag(symbol=legs['short'].symbol, exchange=legs['short'].exchange, currency='USD')
    combo.comboLegs = [
        ComboLeg(conId=legs['short'].conId, ratio=1, action='BUY', exchange=legs['short'].exchange),
        ComboLeg(conId=legs['long'].conId, ratio=1, action='SELL', exchange=legs['long'].exchange),
    ]
    order = MarketOrder('BUY', qty)
    order.tif = 'DAY'
    order.orderRef = OVERLAY_ORDER_REF
    trade = ib.placeOrder(combo, order)
    return trade


# ---------------------------------------------------------------------------
# Main sleeve -- legged (2-leg x 2) condor order placement. Re-added 2026-12-04: the 4-leg
# combo has now failed to reach the exchange (Error 10147, permId never leaves 0) on BOTH the
# paper account and this real live account, across many separate days, even with TWS's API
# precautionary-settings bypass enabled -- so neither "paper simulation" nor "unconfirmed combo
# popup" explains it; root cause still unknown. Splitting into the condor's two natural
# verticals (call spread, put spread) is the one variable left untested that's cheap to try:
# 2-leg verticals of this exact shape (same account, same exchange routing) fill reliably every
# day via trade_fade.py. Duplicated from submit_entry_order_2leg/submit_exit_order_2leg
# (overlay) rather than shared, tagged with the main sleeve's own ORDER_REF -- same policy
# already used throughout this file of keeping the two sleeves fully independent.
# ---------------------------------------------------------------------------
def submit_entry_order_2leg_main(ib, legs, qty, net_credit):
    combo = Bag(symbol=legs['short'].symbol, exchange=legs['short'].exchange, currency='USD')
    combo.comboLegs = [
        ComboLeg(conId=legs['short'].conId, ratio=1, action='SELL', exchange=legs['short'].exchange),
        ComboLeg(conId=legs['long'].conId, ratio=1, action='BUY', exchange=legs['long'].exchange),
    ]
    order = LimitOrder('BUY', qty, round(-net_credit, 2))
    order.tif = 'DAY'
    order.orderRef = ORDER_REF
    trade = ib.placeOrder(combo, order)
    return trade


def submit_exit_order_2leg_main(ib, legs, qty):
    combo = Bag(symbol=legs['short'].symbol, exchange=legs['short'].exchange, currency='USD')
    combo.comboLegs = [
        ComboLeg(conId=legs['short'].conId, ratio=1, action='BUY', exchange=legs['short'].exchange),
        ComboLeg(conId=legs['long'].conId, ratio=1, action='SELL', exchange=legs['long'].exchange),
    ]
    order = MarketOrder('BUY', qty)
    order.tif = 'DAY'
    order.orderRef = ORDER_REF
    trade = ib.placeOrder(combo, order)
    return trade


def wait_for_fill(ib, trade, timeout=FILL_POLL_TIMEOUT):
    """Block (via ib.sleep, which still pumps the event loop) until the trade
    fills or the timeout elapses. Returns (filled: bool, avg_fill_price or None)."""
    deadline = pytime.time() + timeout
    while pytime.time() < deadline:
        if trade.orderStatus.status == 'Filled':
            return True, trade.orderStatus.avgFillPrice
        if trade.orderStatus.status in ('Cancelled', 'ApiCancelled', 'Inactive'):
            return False, None
        ib.sleep(1)
    return False, None


# ---------------------------------------------------------------------------
# Entry / exit
# ---------------------------------------------------------------------------
def reconcile_existing_positions(ib, states, today_str):
    """On (re)connect or before every entry attempt, fold any iron-condor combo already open in
    the account for today's expiry into DayState if this process has no record of it. Without
    this, a restart -- or a prior order whose local status misreported 'Cancelled' but which
    filled for real anyway, sometimes minutes later -- silently orphans a real position. Added
    2026-11-10 after the same bug was caught live on trade_fade.py (IBKR's cancelOrder is not
    instantaneous; a resting order can still match well after we gave up and moved on).
    SCOPED STRICTLY to this bot's own fills via ORDER_REF -- this account runs other strategies
    against the same SPX/QQQ 0DTE universe."""
    today_compact = today_str.replace('-', '')
    try:
        positions = ib.positions()
        fills = ib.reqExecutions()
    except Exception as e:
        log.error(f'reconcile: failed to fetch positions/executions ({e}); skipping reconciliation this poll.')
        return

    our_fills = [f for f in fills if f.execution.orderRef == ORDER_REF]
    held_conids = {p.contract.conId for p in positions
                   if p.contract.secType == 'OPT' and p.contract.lastTradeDateOrContractMonth == today_compact
                   and p.position != 0}

    for sym, state in states.items():
        if state.entered:
            continue
        sym_fills = [f for f in our_fills if f.contract.conId in held_conids and f.contract.symbol == sym]
        short_call = next((f for f in sym_fills if f.contract.right == 'C' and f.execution.side == 'SLD'), None)
        long_call = next((f for f in sym_fills if f.contract.right == 'C' and f.execution.side == 'BOT'), None)
        short_put = next((f for f in sym_fills if f.contract.right == 'P' and f.execution.side == 'SLD'), None)
        long_put = next((f for f in sym_fills if f.contract.right == 'P' and f.execution.side == 'BOT'), None)
        if not all((short_call, long_call, short_put, long_put)):
            continue  # no complete 4-leg ic position open for this symbol right now

        def leg_avg(conid, side):
            matching = [f for f in our_fills if f.contract.conId == conid and f.execution.side == side]
            qty = sum(f.execution.shares for f in matching)
            avg = sum(f.execution.price * f.execution.shares for f in matching) / qty
            return qty, avg

        sc_qty, sc_avg = leg_avg(short_call.contract.conId, 'SLD')
        lc_qty, lc_avg = leg_avg(long_call.contract.conId, 'BOT')
        sp_qty, sp_avg = leg_avg(short_put.contract.conId, 'SLD')
        lp_qty, lp_avg = leg_avg(long_put.contract.conId, 'BOT')
        qty = min(sc_qty, lc_qty, sp_qty, lp_qty)
        net_credit = (sc_avg - lc_avg) + (sp_avg - lp_avg)

        legs = {
            'short_call': short_call.contract, 'long_call': long_call.contract,
            'short_put': short_put.contract, 'long_put': long_put.contract,
        }
        state.entered = True
        state.entry_filled = True
        state.position = {
            'short_call': short_call.contract.strike, 'long_call': long_call.contract.strike,
            'short_put': short_put.contract.strike, 'long_put': long_put.contract.strike,
            'legs': legs, 'qty': qty, 'credit': net_credit, 'filled_credit': net_credit,
        }
        msg = (f'{sym}: RECONCILED existing iron condor from a prior instance -- {qty:.0f}x '
               f'short_call={legs["short_call"].strike} long_call={legs["long_call"].strike} '
               f'short_put={legs["short_put"].strike} long_put={legs["long_put"].strike} '
               f'@ {net_credit:.2f} credit (now under normal exit management)')
        log.info(msg)
        add_note(state, msg)


def _enter_2leg_with_retry(ib, symbol, state, legs2, qty, quoted_credit, label,
                            submit_fn=submit_entry_order_2leg_main):
    """Submit one combo (originally just a 2-leg vertical -- the condor's call side or put
    side -- now also reused for the full 4-leg condor via submit_fn=submit_entry_order,
    see try_enter) with the same cancel-retry-reconfirm pattern, PLUS the post-loop broker
    recheck (added 2026-12-03 after a real fill was missed because only the between-attempts
    checks had it, not the final attempt's timeout). Returns (filled, avg_price) --
    avg_price already in the plain-positive credit convention, same as every other credit
    value in this file. `legs2` despite the name is just whatever leg dict `submit_fn`
    expects (2-key short/long for the vertical submitters, 4-key short_call/long_call/
    short_put/long_put for submit_entry_order) -- _combo_is_open/_combo_is_flat are generic
    over legs.values() either way."""
    trade = None
    filled, avg_price = False, None
    credit_try = round_to_tick(quoted_credit)
    for attempt in range(ENTRY_RETRY_MAX + 1):
        if attempt > 0:
            try:
                ib.cancelOrder(trade.order)
            except Exception:
                pass
            for _ in range(10):
                if trade.orderStatus.status in ('Cancelled', 'ApiCancelled', 'Inactive'):
                    break
                if trade.orderStatus.status == 'Filled':
                    break
                ib.sleep(1)
            if trade.orderStatus.status == 'Filled' or (trade.orderStatus.filled or 0) > 0:
                filled, avg_price = True, -trade.orderStatus.avgFillPrice
                break
            if _combo_is_open(ib, legs2):
                log.warning(f'{symbol}: {label} entry status={trade.orderStatus.status} but broker '
                            f'shows both legs held -- treating as filled (status lied), not retrying.')
                filled, avg_price = True, (-trade.orderStatus.avgFillPrice if trade.orderStatus.avgFillPrice
                                            else credit_try)
                break
            credit_try = round_to_tick(credit_try - ENTRY_RETRY_CONCESSION)
            if credit_try <= 0:
                log.warning(f'{symbol}: {label} entry retry concession would cross zero credit; giving up.')
                break
            log.info(f'{symbol}: {label} entry retry {attempt}/{ENTRY_RETRY_MAX} at {credit_try:.2f} credit '
                     f'(originally quoted {quoted_credit:.2f}).')

        trade = submit_fn(ib, legs2, qty, credit_try)
        log.info(f'{symbol}: {label} entry order submitted: {trade.order}')
        add_note(state, f'{label} entry order submitted @ {credit_try:.2f} credit limit '
                         f'(attempt {attempt + 1}/{ENTRY_RETRY_MAX + 1}); waiting for fill...')

        filled, avg_price = wait_for_fill(ib, trade)
        if filled:
            avg_price = -avg_price if avg_price else avg_price
            break

    if not filled:
        # Same final-attempt gap fix as the 4-leg path: the loop above only rechecks the
        # broker BETWEEN attempts -- the last attempt's timeout falls straight through with
        # no such check, so do one more here before concluding there's nothing open.
        try:
            ib.cancelOrder(trade.order)
        except Exception:
            pass
        ib.sleep(3)
        if trade.orderStatus.status == 'Filled' or (trade.orderStatus.filled or 0) > 0:
            filled, avg_price = True, -trade.orderStatus.avgFillPrice
        elif _combo_is_open(ib, legs2):
            log.warning(f'{symbol}: {label} entry status={trade.orderStatus.status} after the final '
                        f'attempt, but broker shows both legs held -- treating as filled (status lied).')
            filled, avg_price = True, (-trade.orderStatus.avgFillPrice if trade.orderStatus.avgFillPrice
                                        else credit_try)

    # Last resort, added 2026-12-04: every normal attempt above ran on the SAME connection and
    # repeated the identical Error-10147 stuck-order failure (see _reconnect_ib's docstring).
    # Loop up to ENTRY_RECONNECT_RETRY_MAX more reconnect-and-resubmit cycles before giving up
    # on this side for the day -- one reconnect isn't assumed sufficient, since today's failure
    # reproduced identically 3 times in a row on the original connection.
    for reconnect_attempt in range(1, ENTRY_RECONNECT_RETRY_MAX + 1):
        if filled:
            break
        msg = (f'{symbol}: {label} still unfilled -- reconnect-retry {reconnect_attempt}/{ENTRY_RECONNECT_RETRY_MAX} '
               f'(reconnecting IB session for one more attempt).')
        log.warning(msg)
        add_note(state, msg)
        try:
            _reconnect_ib(ib)
        except Exception as e:
            log.error(f'{symbol}: {label} reconnect failed ({e}); giving up on this side for today.')
            break

        credit_try = round_to_tick(credit_try - ENTRY_RETRY_CONCESSION)
        if credit_try <= 0:
            log.warning(f'{symbol}: {label} post-reconnect concession would cross zero credit; giving up.')
            break

        trade = submit_fn(ib, legs2, qty, credit_try)
        log.info(f'{symbol}: {label} entry order submitted (post-reconnect {reconnect_attempt}): {trade.order}')
        add_note(state, f'{label} entry order submitted @ {credit_try:.2f} credit limit '
                         f'(post-reconnect attempt {reconnect_attempt}/{ENTRY_RECONNECT_RETRY_MAX}); waiting for fill...')
        filled, avg_price = wait_for_fill(ib, trade)
        if filled:
            avg_price = -avg_price if avg_price else avg_price
            break
        try:
            ib.cancelOrder(trade.order)
        except Exception:
            pass
        ib.sleep(3)
        if trade.orderStatus.status == 'Filled' or (trade.orderStatus.filled or 0) > 0:
            filled, avg_price = True, -trade.orderStatus.avgFillPrice
        elif _combo_is_open(ib, legs2):
            log.warning(f'{symbol}: {label} entry status={trade.orderStatus.status} after post-reconnect '
                        f'attempt {reconnect_attempt}, but broker shows both legs held -- treating as '
                        f'filled (status lied).')
            filled, avg_price = True, (-trade.orderStatus.avgFillPrice if trade.orderStatus.avgFillPrice
                                        else credit_try)

    return filled, avg_price


def try_enter(ib, symbol, state: DayState):
    if state.entered or state.day_skipped:
        return
    if not DRY_RUN:
        # Re-check real broker state before ever submitting a new order. Confirmed live on
        # 2026-11-10 (trade_fade.py): a "cancelled" order can still fill for real minutes later,
        # well past any short post-submission check -- every poll needs to verify before
        # potentially submitting another order on top of one that might yet land.
        reconcile_existing_positions(ib, {symbol: state}, now_ny().strftime('%Y-%m-%d'))
        if state.entered:
            return
    if USE_GEX[symbol]:
        if not check_gex_and_maybe_enter(state, symbol):
            return
    else:
        if now_ny().time() < dtime(10, 30):  # shifted with GEX_CHECKPOINTS, 2026-12-11 -- see its comment
            return

    trading_class = TRADING_CLASS[symbol]
    expiry = now_ny().strftime('%Y%m%d')
    width = WIDTH[symbol]
    close_t = now_ny().replace(hour=16, minute=0, second=0, microsecond=0)
    T = (close_t - now_ny()).total_seconds() / (365 * 24 * 3600)
    if T <= 0:
        log.error(f'{symbol}: past market close, cannot compute T; marking day done.')
        state.entered = True
        return

    call_chain = owl_chain(symbol, 'call')
    put_chain = owl_chain(symbol, 'put')
    if call_chain is None or put_chain is None:
        add_note(state, 'OWL chain unavailable this poll; will retry.')
        return

    spot = call_chain.get('spot') or put_chain.get('spot')
    if not spot:
        add_note(state, 'OWL chain returned no spot; will retry.')
        return
    state.last_underlying = spot
    state.spot_at_entry = spot

    calls = call_chain.get('contracts', [])
    puts = put_chain.get('contracts', [])
    if not calls or not puts:
        add_note(state, 'OWL chain returned no contracts; will retry.')
        return

    atm_call, atm_put = find_atm(calls, spot), find_atm(puts, spot)
    em = (contract_price(atm_call) or 0) + (contract_price(atm_put) or 0)
    state.em_pct = em / spot * 100 if spot else None

    short_call_c = pick_delta_strike(calls, spot, T, 'C')
    short_put_c = pick_delta_strike(puts, spot, T, 'P')
    if short_call_c is None or short_put_c is None:
        add_note(state, 'Could not find 0.10-delta strikes from OWL chain yet; will retry.')
        return

    long_call_c = pick_nearest_strike(calls, short_call_c['strike'] + width)
    long_put_c = pick_nearest_strike(puts, short_put_c['strike'] - width)
    if long_call_c['strike'] == short_call_c['strike'] or long_put_c['strike'] == short_put_c['strike']:
        log.error(f'{symbol}: strike collision; aborting entry, marking day done.')
        state.entered = True
        return

    sc_px, lc_px = contract_price(short_call_c), contract_price(long_call_c)
    sp_px, lp_px = contract_price(short_put_c), contract_price(long_put_c)
    if None in (sc_px, lc_px, sp_px, lp_px):
        add_note(state, 'Missing OWL price on one or more legs; will retry.')
        return
    net_credit = round((sc_px - lc_px) + (sp_px - lp_px), 2)
    if net_credit <= 0:
        add_note(state, f'Net credit {net_credit} <= 0 from OWL quotes; skipping this attempt.')
        return

    legs = {
        'short_call': build_option(symbol, trading_class, expiry, short_call_c['strike'], 'C'),
        'long_call': build_option(symbol, trading_class, expiry, long_call_c['strike'], 'C'),
        'short_put': build_option(symbol, trading_class, expiry, short_put_c['strike'], 'P'),
        'long_put': build_option(symbol, trading_class, expiry, long_put_c['strike'], 'P'),
    }
    base_qty = CONTRACTS[symbol]
    qty = 0 if SCALE_MULT <= 0 else max(1, round(base_qty * SCALE_MULT))
    if qty == 0:
        msg = f'{symbol}: SCALE_MULT={SCALE_MULT} -- strategy scaled off, skipping entry (signal still logged).'
        log.info(msg)
        add_note(state, msg)
        return

    msg = (f'{symbol}: ENTRY SIGNAL short_call={short_call_c["strike"]} long_call={long_call_c["strike"]} '
           f'short_put={short_put_c["strike"]} long_put={long_put_c["strike"]} net_credit={net_credit:.2f} '
           f'qty={qty}x (OWL spot={spot}, EM%={state.em_pct:.2f})')
    log.info(msg)
    add_note(state, msg)
    state.entry_time = now_ny()

    log_trade_event('entry_signal', symbol, state.entry_time.strftime('%Y-%m-%d'), {
        'entry_time': state.entry_time.strftime('%H:%M:%S'), 'spot': spot, 'em_pct': state.em_pct,
        'short_call': short_call_c['strike'], 'long_call': long_call_c['strike'],
        'short_put': short_put_c['strike'], 'long_put': long_put_c['strike'],
        'qty': qty, 'quoted_net_credit': net_credit,
    })

    if DRY_RUN:
        add_note(state, f'[DRY RUN] Would SELL {qty}x iron condor @ {net_credit:.2f} credit. No order placed.')
        state.entered = True
        state.entry_filled = True
        state.position = {
            'short_call': short_call_c['strike'], 'long_call': long_call_c['strike'],
            'short_put': short_put_c['strike'], 'long_put': long_put_c['strike'],
            'legs': legs, 'qty': qty, 'credit': net_credit, 'dry_run': True,
        }
        return

    try:
        ib.qualifyContracts(*legs.values())
    except Exception as e:
        log.error(f'{symbol}: leg qualification failed ({e}); will retry next poll.')
        return

    ibkr_credit = ibkr_live_net_credit(ib, [(legs['short_call'], legs['long_call']),
                                             (legs['short_put'], legs['long_put'])])
    if ibkr_credit is not None and ibkr_credit > 0:
        if abs(ibkr_credit - net_credit) > 0.10:
            log.warning(f'{symbol}: OWL quoted {net_credit:.2f} credit but live IBKR shows {ibkr_credit:.2f} -- '
                        f'using the IBKR price for the order (OWL can be stale enough to get rejected by '
                        f'TWS\'s own price-reasonability check otherwise, see ibkr_live_net_credit docstring).')
            add_note(state, f'{symbol}: entry re-priced from OWL {net_credit:.2f} to IBKR {ibkr_credit:.2f}.')
        net_credit = ibkr_credit
    else:
        # OWL kept as backup data source (2026-12-16) -- IBKR is preferred whenever it has a
        # live two-sided quote on all 4 legs, but a live-quote hiccup shouldn't cost an entire
        # entry opportunity. Falling back to OWL here doesn't reopen the Error-202 hole by
        # itself: that was caused by OWL being stale relative to a market IBKR could see fine,
        # which is exactly the case this branch does NOT cover (no IBKR data to compare
        # against at all).
        log.info(f'{symbol}: no live two-sided IBKR quote on all 4 legs -- falling back to OWL credit {net_credit:.2f}.')

    state.entered = True
    state.position = {
        'short_call': short_call_c['strike'], 'long_call': long_call_c['strike'],
        'short_put': short_put_c['strike'], 'long_put': long_put_c['strike'],
        'legs': legs, 'qty': qty, 'credit': net_credit,
    }

    # Back to a single 4-leg combo order (reverted 2026-12-07). The 2-leg call-spread/
    # put-spread split (2026-12-04) was tried specifically to work around Error 10147
    # (orders stuck in PendingSubmit, permId never assigned -- see _reconnect_ib's
    # docstring), but it failed identically on both legs that same day, so splitting
    # wasn't the fix. The reconnect-and-resubmit fallback added that same day (now in
    # _enter_2leg_with_retry, used here via submit_fn=submit_entry_order) is the part
    # that's actually aimed at the real failure mode, and applies just as well to one
    # 4-leg combo -- so going back to one order removes the asymmetric-fill/unwind-a-
    # lone-vertical complexity without giving up that mitigation.
    filled, avg_price = _enter_2leg_with_retry(
        ib, symbol, state, legs, qty, net_credit, 'condor', submit_fn=submit_entry_order)

    if filled:
        fill_credit = avg_price if avg_price else net_credit
        state.entry_filled = True
        state.position['filled_credit'] = fill_credit
        msg2 = f'{symbol}: ENTRY FILLED @ {fill_credit:.2f} (quoted {net_credit:.2f}).'
        log.info(msg2)
        add_note(state, msg2)
    else:
        msg2 = f'{symbol}: entry never filled after retries. Giving up for today.'
        log.warning(msg2)
        add_note(state, msg2)


# ---------------------------------------------------------------------------
# Overlay sleeve (13:00 single-side 2-leg spread, direction by spot vs the
# 09:30 open) -- entirely separate state/entry/exit from the main sleeve
# above. See ic_combined/ic_combined_report.html for the backtest this
# mirrors (Sleeve B there). Deliberately NOT sharing try_enter/check_exit
# with the main sleeve, even though much of the logic rhymes -- keeping
# them fully independent means nothing here can change the main sleeve's
# (already-live, already-verified) behavior.
# ---------------------------------------------------------------------------
def maybe_record_open_spot(symbol, state: DayState):
    """Called every poll from 09:30 onward until it succeeds once. Records the
    first OWL spot reading of the day as this sleeve's "09:30 open" proxy --
    the backtest used the 09:30 1-min bar's open, which is within a poll
    cycle or two of what this captures live (OWL has no historical intraday
    bars with a day param to fetch the exact bar after the fact)."""
    if state.open_spot is not None:
        return
    if now_ny().time() < dtime(9, 30):
        return
    chain = owl_chain(symbol, 'call')
    if chain is None:
        return
    spot = chain.get('spot')
    if spot:
        state.open_spot = spot
        add_note(state, f'{symbol}: overlay recorded open proxy {spot:.2f} at {now_ny().strftime("%H:%M:%S")}.')


def reconcile_existing_positions_overlay(ib, states, today_str):
    """Overlay-sleeve mirror of reconcile_existing_positions -- same reasoning
    (a restart, or a locally-miscancelled order that filled anyway, must not
    orphan a real position), scoped to OVERLAY_ORDER_REF and matched as a
    2-leg (not 4-leg) spread on whichever side (C or P) has a complete
    short+long pair."""
    today_compact = today_str.replace('-', '')
    try:
        positions = ib.positions()
        fills = ib.reqExecutions()
    except Exception as e:
        log.error(f'reconcile(overlay): failed to fetch positions/executions ({e}); skipping this poll.')
        return

    our_fills = [f for f in fills if f.execution.orderRef == OVERLAY_ORDER_REF]
    held_conids = {p.contract.conId for p in positions
                   if p.contract.secType == 'OPT' and p.contract.lastTradeDateOrContractMonth == today_compact
                   and p.position != 0}

    for sym, state in states.items():
        if state.entered:
            continue
        sym_fills = [f for f in our_fills if f.contract.conId in held_conids and f.contract.symbol == sym]

        for right, side in (('C', 'call'), ('P', 'put')):
            short_leg = next((f for f in sym_fills if f.contract.right == right and f.execution.side == 'SLD'), None)
            long_leg = next((f for f in sym_fills if f.contract.right == right and f.execution.side == 'BOT'), None)
            if not (short_leg and long_leg):
                continue

            def leg_avg(conid, exec_side):
                matching = [f for f in our_fills if f.contract.conId == conid and f.execution.side == exec_side]
                qty = sum(f.execution.shares for f in matching)
                avg = sum(f.execution.price * f.execution.shares for f in matching) / qty
                return qty, avg

            s_qty, s_avg = leg_avg(short_leg.contract.conId, 'SLD')
            l_qty, l_avg = leg_avg(long_leg.contract.conId, 'BOT')
            qty = min(s_qty, l_qty)
            net_credit = s_avg - l_avg

            legs = {'short': short_leg.contract, 'long': long_leg.contract}
            state.entered = True
            state.entry_filled = True
            state.position = {
                'side': side, 'short': short_leg.contract.strike, 'long': long_leg.contract.strike,
                'short_call': short_leg.contract.strike if side == 'call' else None,
                'long_call': long_leg.contract.strike if side == 'call' else None,
                'short_put': short_leg.contract.strike if side == 'put' else None,
                'long_put': long_leg.contract.strike if side == 'put' else None,
                'legs': legs, 'qty': qty, 'credit': net_credit, 'filled_credit': net_credit,
            }
            msg = (f'{sym}: RECONCILED existing overlay {side} spread from a prior instance -- {qty:.0f}x '
                   f'short={legs["short"].strike} long={legs["long"].strike} @ {net_credit:.2f} credit '
                   f'(now under normal exit management)')
            log.info(msg)
            add_note(state, msg)
            break  # found this symbol's open overlay position -- don't also check the other side


def try_enter_overlay(ib, symbol, state: DayState):
    if state.entered or state.day_skipped:
        return
    if not DRY_RUN:
        reconcile_existing_positions_overlay(ib, {symbol: state}, now_ny().strftime('%Y-%m-%d'))
        if state.entered:
            return
    if now_ny().time() < OVERLAY_ENTRY_TIME:
        return
    if state.open_spot is None:
        add_note(state, f'{symbol}: overlay has no recorded 09:30 open yet -- cannot pick a direction; will retry.')
        return

    trading_class = TRADING_CLASS[symbol]
    expiry = now_ny().strftime('%Y%m%d')
    width = WIDTH[symbol]
    close_t = now_ny().replace(hour=16, minute=0, second=0, microsecond=0)
    T = (close_t - now_ny()).total_seconds() / (365 * 24 * 3600)
    if T <= 0:
        log.error(f'{symbol}: overlay past market close, cannot compute T; marking day done.')
        state.entered = True
        return

    call_chain = owl_chain(symbol, 'call')
    put_chain = owl_chain(symbol, 'put')
    if call_chain is None or put_chain is None:
        add_note(state, f'{symbol}: overlay OWL chain unavailable this poll; will retry.')
        return
    spot = call_chain.get('spot') or put_chain.get('spot')
    if not spot:
        add_note(state, f'{symbol}: overlay OWL chain returned no spot; will retry.')
        return

    side = 'call' if spot >= state.open_spot else 'put'

    # SPX only: one-shot GEX read at 13:00 (not the main sleeve's checkpoint escalation --
    # this sleeve has exactly one entry time, so exactly one check, per the backtest).
    # Gated on OVERLAY_USE_GEX (currently off for both symbols), not the main sleeve's USE_GEX.
    if OVERLAY_USE_GEX[symbol]:
        gex_data = owl_gex_oi(symbol)
        if gex_data is None:
            add_note(state, f'{symbol}: overlay OWL gex_oi unavailable at 13:00 check; will retry.')
            return
        net = gex_data.get('net')
        state.gex_last_value = net
        state.gex_last_checked = now_ny().strftime('%H:%M:%S')
        if net is None or net <= 0:
            state.day_skipped = True
            state.day_resolved = True
            add_note(state, f'{symbol}: overlay GEX={net} at 13:00 -- not positive, skipping overlay today.')
            return
        add_note(state, f'{symbol}: overlay GEX positive ({net:.2f}) at 13:00.')

    state.last_underlying = spot
    state.spot_at_entry = spot

    right = 'C' if side == 'call' else 'P'
    contracts = (call_chain if side == 'call' else put_chain).get('contracts', [])
    if not contracts:
        add_note(state, f'{symbol}: overlay OWL chain returned no {side} contracts; will retry.')
        return

    state.em_pct = None   # not a meaningful figure for a single-side spread; left unset

    short_c = pick_delta_strike(contracts, spot, T, right)
    if short_c is None:
        add_note(state, f'{symbol}: overlay could not find a 0.10-delta {side} strike yet; will retry.')
        return
    target_long = short_c['strike'] + width if side == 'call' else short_c['strike'] - width
    long_c = pick_nearest_strike(contracts, target_long)
    if long_c['strike'] == short_c['strike']:
        log.error(f'{symbol}: overlay strike collision; aborting entry, marking day done.')
        state.entered = True
        return

    s_px, l_px = contract_price(short_c), contract_price(long_c)
    if None in (s_px, l_px):
        add_note(state, f'{symbol}: overlay missing OWL price on one or more legs; will retry.')
        return
    net_credit = round(s_px - l_px, 2)
    if net_credit <= 0:
        add_note(state, f'{symbol}: overlay net credit {net_credit} <= 0 from OWL quotes; skipping this attempt.')
        return

    legs = {
        'short': build_option(symbol, trading_class, expiry, short_c['strike'], right),
        'long': build_option(symbol, trading_class, expiry, long_c['strike'], right),
    }
    base_qty = CONTRACTS[symbol]
    qty = 0 if SCALE_MULT <= 0 else max(1, round(base_qty * SCALE_MULT))
    if qty == 0:
        msg = f'{symbol}: overlay SCALE_MULT={SCALE_MULT} -- scaled off, skipping entry (signal still logged).'
        log.info(msg)
        add_note(state, msg)
        return

    msg = (f'{symbol}: OVERLAY ENTRY SIGNAL side={side} short={short_c["strike"]} long={long_c["strike"]} '
           f'net_credit={net_credit:.2f} qty={qty}x (OWL spot={spot}, open={state.open_spot:.2f})')
    log.info(msg)
    add_note(state, msg)
    state.entry_time = now_ny()

    log_trade_event('overlay_entry_signal', symbol, state.entry_time.strftime('%Y-%m-%d'), {
        'entry_time': state.entry_time.strftime('%H:%M:%S'), 'side': side, 'spot': spot,
        'open_spot': state.open_spot, 'short': short_c['strike'], 'long': long_c['strike'],
        'qty': qty, 'quoted_net_credit': net_credit,
    })

    pos_strikes = dict(
        short_call=short_c['strike'] if side == 'call' else None,
        long_call=long_c['strike'] if side == 'call' else None,
        short_put=short_c['strike'] if side == 'put' else None,
        long_put=long_c['strike'] if side == 'put' else None,
    )

    if DRY_RUN:
        add_note(state, f'{symbol}: [DRY RUN] Would SELL {qty}x {side} spread @ {net_credit:.2f} credit. No order placed.')
        state.entered = True
        state.entry_filled = True
        state.position = {'side': side, 'short': short_c['strike'], 'long': long_c['strike'], **pos_strikes,
                           'legs': legs, 'qty': qty, 'credit': net_credit, 'dry_run': True}
        return

    try:
        ib.qualifyContracts(*legs.values())
    except Exception as e:
        log.error(f'{symbol}: overlay leg qualification failed ({e}); will retry next poll.')
        return

    ibkr_credit = ibkr_live_net_credit(ib, [(legs['short'], legs['long'])])
    if ibkr_credit is not None and ibkr_credit > 0:
        if abs(ibkr_credit - net_credit) > 0.10:
            log.warning(f'{symbol}: overlay OWL quoted {net_credit:.2f} credit but live IBKR shows {ibkr_credit:.2f} -- '
                        f'using the IBKR price for the order.')
            add_note(state, f'{symbol}: overlay entry re-priced from OWL {net_credit:.2f} to IBKR {ibkr_credit:.2f}.')
        net_credit = ibkr_credit
    else:
        # OWL kept as backup data source -- see the main-sleeve version of this check for why.
        log.info(f'{symbol}: overlay no live two-sided IBKR quote on both legs -- falling back to OWL credit {net_credit:.2f}.')

    trade = None
    filled, avg_price = False, None
    credit_try = round_to_tick(net_credit)
    for attempt in range(ENTRY_RETRY_MAX + 1):
        if attempt > 0:
            # Same reasoning as the main sleeve's retry loop (try_enter) -- cancelOrder isn't
            # instantaneous, so confirm the prior attempt is genuinely terminal (or secretly
            # filled) before ever submitting a second order on top of it.
            try:
                ib.cancelOrder(trade.order)
            except Exception:
                pass
            for _ in range(10):
                if trade.orderStatus.status in ('Cancelled', 'ApiCancelled', 'Inactive'):
                    break
                if trade.orderStatus.status == 'Filled':
                    break
                ib.sleep(1)
            if trade.orderStatus.status == 'Filled' or (trade.orderStatus.filled or 0) > 0:
                # see the sign-convention note in the main condor's equivalent branch above
                filled, avg_price = True, -trade.orderStatus.avgFillPrice
                break
            if _combo_is_open(ib, legs):
                log.warning(f'{symbol}: overlay entry order status={trade.orderStatus.status} but broker '
                            f'shows both legs held -- treating as filled (status lied), not retrying.')
                filled, avg_price = True, (-trade.orderStatus.avgFillPrice if trade.orderStatus.avgFillPrice else credit_try)
                break
            credit_try = round_to_tick(credit_try - ENTRY_RETRY_CONCESSION)
            if credit_try <= 0:
                log.warning(f'{symbol}: overlay entry retry concession would cross zero credit; giving up.')
                break
            log.info(f'{symbol}: overlay entry retry {attempt}/{ENTRY_RETRY_MAX} at {credit_try:.2f} credit '
                     f'(originally quoted {net_credit:.2f}).')

        trade = submit_entry_order_2leg(ib, legs, qty, credit_try)
        log.info(f'{symbol}: overlay entry order submitted: {trade.order}')
        add_note(state, f'{symbol}: overlay entry order submitted @ {credit_try:.2f} credit limit '
                         f'(attempt {attempt + 1}/{ENTRY_RETRY_MAX + 1}); waiting for fill...')
        state.entered = True
        state.position = {'side': side, 'short': short_c['strike'], 'long': long_c['strike'], **pos_strikes,
                           'legs': legs, 'qty': qty, 'credit': credit_try, 'entry_trade': trade}

        filled, avg_price = wait_for_fill(ib, trade)
        if filled:
            # wait_for_fill returns the RAW combo avgFillPrice (negative for a credit) --
            # negate here too, same convention as the manual retry-loop branches above.
            avg_price = -avg_price if avg_price else avg_price
            break

    if not filled:
        # Same gap as the main condor's equivalent block -- the loop's cancel-and-recheck
        # dance only runs BETWEEN attempts, never after the final one times out. One more
        # broker check here before concluding there's nothing open.
        try:
            ib.cancelOrder(trade.order)
        except Exception:
            pass
        ib.sleep(3)
        if trade.orderStatus.status == 'Filled' or (trade.orderStatus.filled or 0) > 0:
            filled, avg_price = True, -trade.orderStatus.avgFillPrice
        elif _combo_is_open(ib, legs):
            log.warning(f'{symbol}: overlay entry status={trade.orderStatus.status} after the final '
                        f'attempt, but broker shows both legs held -- treating as filled (status lied).')
            filled, avg_price = True, (-trade.orderStatus.avgFillPrice if trade.orderStatus.avgFillPrice
                                        else credit_try)

    if filled:
        fill_credit = avg_price if avg_price else credit_try
        state.entry_filled = True
        state.position['filled_credit'] = fill_credit
        msg2 = f'{symbol}: OVERLAY ENTRY FILLED @ {fill_credit:.2f} (quoted {net_credit:.2f}).'
        log.info(msg2)
        add_note(state, msg2)
    else:
        msg2 = (f'{symbol}: overlay entry still NOT filled after {ENTRY_RETRY_MAX + 1} attempt(s) '
                f'(last status={trade.orderStatus.status}, last credit tried={credit_try:.2f}). '
                f'Giving up for today; not retrying further.')
        log.warning(msg2)
        add_note(state, msg2)


def check_exit_overlay(ib, symbol, state: DayState):
    """Overlay-sleeve mirror of check_exit -- same zero-out/EOD-flatten rule
    and the same stale-order/broker-verification handling (see check_exit's
    comments for why each branch exists), adapted for a 2-leg spread's
    cost-to-close instead of a 4-leg condor's."""
    if not state.entered or state.closed or not state.position:
        return
    pos = state.position

    if not DRY_RUN and not state.entry_filled:
        entry_trade = pos.get('entry_trade')
        if entry_trade and entry_trade.orderStatus.status == 'Filled':
            state.entry_filled = True
            # same raw-avgFillPrice sign convention as the entry branch above -- negate it
            pos['filled_credit'] = (-entry_trade.orderStatus.avgFillPrice if entry_trade.orderStatus.avgFillPrice
                                     else pos['credit'])
            add_note(state, f'{symbol}: overlay entry fill confirmed late @ {pos["filled_credit"]:.2f}.')
        else:
            return

    legs = pos['legs']
    side = pos['side']
    chain = owl_chain(symbol, 'call' if side == 'call' else 'put')
    if chain is None:
        return
    contracts = {c['strike']: c for c in chain.get('contracts', [])}
    try:
        s_px = contract_price(contracts[pos['short']])
        l_px = contract_price(contracts[pos['long']])
    except KeyError:
        return
    if None in (s_px, l_px):
        return
    cost_to_close = s_px - l_px
    pos['last_cost_to_close'] = cost_to_close

    flatten, reason = False, None
    if cost_to_close <= ZERO_OUT_THRESH:
        flatten, reason = True, f'zeroed out (cost_to_close={cost_to_close:.3f})'
    elif now_ny().time() >= EOD_FLATTEN_TIME:
        flatten, reason = True, 'EOD flatten window'
    if not flatten:
        return

    credit_for_pnl = pos.get('filled_credit', pos['credit'])

    prior = pos.get('exit_trade')
    if not DRY_RUN and prior is not None:
        if prior.orderStatus.status == 'Filled':
            _finalize_exit(symbol, state, pos, credit_for_pnl, prior.orderStatus.avgFillPrice or cost_to_close,
                            pos.get('exit_reason', reason), confirmed=True)
            return
        if _combo_is_flat(ib, legs):
            _finalize_exit(symbol, state, pos, credit_for_pnl, cost_to_close, pos.get('exit_reason', reason), confirmed=False)
            return
        if prior.orderStatus.status not in ('Cancelled', 'ApiCancelled', 'Inactive'):
            submitted_at = pos.get('exit_submitted_at')
            stale = submitted_at is not None and (now_ny() - submitted_at).total_seconds() > STALE_EXIT_SECS
            if stale and cost_to_close <= ZERO_OUT_THRESH:
                try:
                    ib.cancelOrder(prior.order)
                except Exception:
                    pass
                add_note(state, f'{symbol}: overlay exit order stale ({(now_ny()-submitted_at).total_seconds():.0f}s, '
                                 f'status={prior.orderStatus.status}) with cost_to_close still ~0 -- giving up on '
                                 f'this order and recording the exit at current cost rather than waiting further.')
                _finalize_exit(symbol, state, pos, credit_for_pnl, cost_to_close, pos.get('exit_reason', reason),
                                confirmed=False)
                return
            add_note(state, f'{symbol}: overlay previous exit order still live (status={prior.orderStatus.status}); '
                             f'not submitting a duplicate, will re-check next poll.')
            return

    if DRY_RUN:
        pnl_dollar = (credit_for_pnl - cost_to_close) * 100 * pos['qty']
        msg = (f'{symbol}: [DRY RUN] OVERLAY POTENTIAL EXIT ({reason}), cost_to_close={cost_to_close:.3f}, '
               f'theoretical P&L=${pnl_dollar:+.0f}. No order placed.')
        log.info(msg)
        add_note(state, msg)
        state.closed = True
        state.exit_filled = True
        _record_live_ledger(symbol, state, pos, credit_for_pnl, cost_to_close, pnl_dollar, reason)
        return

    trade = submit_exit_order_2leg(ib, legs, pos['qty'])
    pos['exit_trade'] = trade
    pos['exit_reason'] = reason
    pos['exit_submitted_at'] = now_ny()
    log.info(f'{symbol}: overlay exit order submitted: {trade.order}')
    add_note(state, f'{symbol}: overlay exit order submitted ({reason}); waiting for fill...')

    filled, avg_price = wait_for_fill(ib, trade)
    if filled:
        exit_cost = avg_price if avg_price is not None else cost_to_close
        _finalize_exit(symbol, state, pos, credit_for_pnl, exit_cost, reason, confirmed=True)
        return

    ib.sleep(3)
    if _combo_is_flat(ib, legs):
        add_note(state, f'{symbol}: overlay exit order status unclear (local={trade.orderStatus.status}) but '
                         f'broker position confirms flat -- treating as filled @ last quote (no confirmed fill price).')
        _finalize_exit(symbol, state, pos, credit_for_pnl, cost_to_close, reason, confirmed=False)
        return

    msg2 = (f'{symbol}: overlay exit order not confirmed (status={trade.orderStatus.status}) and broker position '
            f'is still open -- NOT marking closed; will retry flatten next poll.')
    log.warning(msg2)
    add_note(state, msg2)


def _advance_exit_leg(ib, symbol, state, pos, side_key, legs2, qty, cost_quote, reason):
    """Per-side (call-spread or put-spread) exit state machine -- the condor's exit is split
    into two independent 2-leg verticals for the same reason the entry is (see
    submit_entry_order_2leg_main's comment). Returns (done, cost, confirmed); cost/confirmed
    are only meaningful when done=True -- confirmed is True only for a genuine fill, False for
    a broker-flat fallback (mirrors the old single-exit-trade's confirmed semantics). Mutates
    pos[f'exit_trade_{side_key}'] / pos[f'exit_done_{side_key}'] / pos[f'exit_cost_{side_key}']
    / pos[f'exit_confirmed_{side_key}'] to track this side's progress across polls, the same
    way the old single exit_trade did for the whole condor."""
    if pos.get(f'exit_done_{side_key}'):
        return True, pos[f'exit_cost_{side_key}'], pos[f'exit_confirmed_{side_key}']

    def _mark_done(cost, confirmed):
        pos[f'exit_done_{side_key}'] = True
        pos[f'exit_cost_{side_key}'] = cost
        pos[f'exit_confirmed_{side_key}'] = confirmed
        return True, cost, confirmed

    prior = pos.get(f'exit_trade_{side_key}')
    if prior is not None:
        if prior.orderStatus.status == 'Filled':
            return _mark_done(prior.orderStatus.avgFillPrice or cost_quote, True)
        if _combo_is_flat(ib, legs2):
            return _mark_done(cost_quote, False)
        if prior.orderStatus.status not in ('Cancelled', 'ApiCancelled', 'Inactive'):
            submitted_at = pos.get(f'exit_submitted_at_{side_key}')
            stale = submitted_at is not None and (now_ny() - submitted_at).total_seconds() > STALE_EXIT_SECS
            if stale and cost_quote <= ZERO_OUT_THRESH:
                try:
                    ib.cancelOrder(prior.order)
                except Exception:
                    pass
                add_note(state, f'{symbol}: {side_key}-spread exit order stale with cost ~0 -- giving up '
                                 f'on this order and recording the exit at current cost.')
                return _mark_done(cost_quote, False)
            add_note(state, f'{symbol}: previous {side_key}-spread exit order still live '
                             f'(status={prior.orderStatus.status}); not submitting a duplicate.')
            return False, None, False
        # prior order is genuinely terminal (cancelled) and broker still shows this side
        # open -- fall through and submit a fresh exit order below.

    trade = submit_exit_order_2leg_main(ib, legs2, qty)
    pos[f'exit_trade_{side_key}'] = trade
    pos[f'exit_submitted_at_{side_key}'] = now_ny()
    log.info(f'{symbol}: {side_key}-spread exit order submitted: {trade.order}')
    add_note(state, f'{side_key}-spread exit order submitted ({reason}); waiting for fill...')

    filled, avg_price = wait_for_fill(ib, trade)
    if filled:
        return _mark_done(avg_price if avg_price is not None else cost_quote, True)

    ib.sleep(3)
    if _combo_is_flat(ib, legs2):
        add_note(state, f'{symbol}: {side_key}-spread exit status unclear but broker confirms flat -- '
                         f'treating as filled @ last quote.')
        return _mark_done(cost_quote, False)

    add_note(state, f'{symbol}: {side_key}-spread exit order not confirmed and broker position still open -- '
                     f'will retry next poll.')
    return False, None, False


def check_exit(ib, symbol, state: DayState):
    if not state.entered or state.closed or not state.position:
        return
    pos = state.position

    # Under the legged (2x 2-leg) entry, both sides fully resolve synchronously inside
    # try_enter -- there's no "late confirmation" case left to catch here. If entry_filled
    # is still False, either neither side filled (give-up, nothing open) or one side filled
    # and was already unwound (which also sets closed=True, caught by the guard above). So
    # entry_filled=False here always means there's genuinely nothing to exit.
    if not DRY_RUN and not state.entry_filled:
        return

    legs = pos['legs']
    call_chain = owl_chain(symbol, 'call')
    put_chain = owl_chain(symbol, 'put')
    if call_chain is None or put_chain is None:
        return
    calls = {c['strike']: c for c in call_chain.get('contracts', [])}
    puts = {c['strike']: c for c in put_chain.get('contracts', [])}
    try:
        sc_px = contract_price(calls[pos['short_call']])
        lc_px = contract_price(calls[pos['long_call']])
        sp_px = contract_price(puts[pos['short_put']])
        lp_px = contract_price(puts[pos['long_put']])
    except KeyError:
        return  # strike not in this chain window (shouldn't happen -- range_pct covers it); retry next poll
    if None in (sc_px, lc_px, sp_px, lp_px):
        return
    cost_to_close = (sc_px - lc_px) + (sp_px - lp_px)
    pos['last_cost_to_close'] = cost_to_close   # last real quote seen -- used as the best estimate
                                                  # if finalize_stale_positions() has to force-resolve
                                                  # this position after OWL/IBKR stop giving clean reads

    flatten, reason = False, None
    if cost_to_close <= ZERO_OUT_THRESH:
        flatten, reason = True, f'zeroed out (cost_to_close={cost_to_close:.3f})'
    elif now_ny().time() >= EOD_FLATTEN_TIME:
        flatten, reason = True, 'EOD flatten window'
    if not flatten:
        return

    credit_for_pnl = pos.get('filled_credit', pos['credit'])

    if DRY_RUN:
        pnl_dollar = (credit_for_pnl - cost_to_close) * 100 * pos['qty']
        msg = (f'{symbol}: [DRY RUN] POTENTIAL EXIT ({reason}), cost_to_close={cost_to_close:.3f}, '
               f'theoretical P&L=${pnl_dollar:+.0f}. No order placed.')
        log.info(msg)
        add_note(state, msg)
        state.closed = True
        state.exit_filled = True
        _record_live_ledger(symbol, state, pos, credit_for_pnl, cost_to_close, pnl_dollar, reason)
        return

    # Exit is split into two independent 2-leg verticals (call spread, put spread), same as
    # entry -- see submit_entry_order_2leg_main's comment. Each side is its own state machine
    # across polls (_advance_exit_leg); the condor is only finalized once both report done.
    pos.setdefault('exit_reason', reason)
    call_legs2 = {'short': legs['short_call'], 'long': legs['long_call']}
    put_legs2 = {'short': legs['short_put'], 'long': legs['long_put']}
    call_done, call_cost, call_confirmed = _advance_exit_leg(
        ib, symbol, state, pos, 'call', call_legs2, pos['qty'], sc_px - lc_px, pos['exit_reason'])
    put_done, put_cost, put_confirmed = _advance_exit_leg(
        ib, symbol, state, pos, 'put', put_legs2, pos['qty'], sp_px - lp_px, pos['exit_reason'])
    if call_done and put_done:
        exit_cost = round(call_cost + put_cost, 2)
        _finalize_exit(symbol, state, pos, credit_for_pnl, exit_cost, pos['exit_reason'],
                        confirmed=call_confirmed and put_confirmed)


def _combo_is_flat(ib, legs):
    """True if every leg of this iron condor now shows zero position on the broker --
    the only reliable way to tell a genuinely-cancelled exit order from one whose local
    status lied (see check_exit's exit-submission comment)."""
    conids = {c.conId for c in legs.values()}
    held = {p.contract.conId for p in ib.positions() if p.position != 0}
    return conids.isdisjoint(held)


def _combo_is_open(ib, legs):
    """True if every leg of this combo shows a non-zero position on the broker -- the
    entry-side mirror of _combo_is_flat, used to catch a local 'Cancelled' status that
    lied because the order actually filled moments after cancelOrder was issued. Confirmed
    live 2026-11-23: an SPX entry retry saw Error 10349 + 'Cancelled' on the prior attempt,
    retried at a lower credit, and that first order filled for real a few seconds later --
    leaving two real condors open (double size) that the bot only ever tracked one of."""
    conids = {c.conId for c in legs.values()}
    held = {p.contract.conId for p in ib.positions() if p.position != 0}
    return conids.issubset(held)


def _finalize_exit(symbol, state, pos, credit_for_pnl, exit_cost, reason, confirmed):
    pnl_dollar = (credit_for_pnl - exit_cost) * 100 * pos['qty']
    state.closed = True
    state.exit_filled = confirmed
    tag = 'EXIT FILLED' if confirmed else 'exit filled (unconfirmed price, broker-verified flat)'
    msg2 = f'{symbol}: {tag} @ {exit_cost:.3f}. P&L=${pnl_dollar:+.0f} (entry credit {credit_for_pnl:.2f}).'
    log.info(msg2)
    add_note(state, msg2)
    pos['exit_cost'] = exit_cost
    pos['pnl_dollar'] = pnl_dollar
    pos['exit_reason'] = reason
    _record_live_ledger(symbol, state, pos, credit_for_pnl, exit_cost, pnl_dollar, reason, filled=confirmed)


def finalize_stale_positions(ib, states):
    """Called once per day, shortly after market close, for any symbol still
    entered-but-not-closed. The Error 10349 TIF artifact can leave an exit
    order stuck in a non-terminal local status all the way through close
    (see check_exit's stale-order branch), and once OWL's chain stops
    returning clean post-expiry quotes for a 0DTE contract, check_exit can
    no longer resolve it on its own -- confirmed live 2026-11: a position
    left in exactly this state just sits with closed=False forever, with no
    ledger record of what actually happened to it, until the next day's
    reset silently wipes the state.

    Checks the REAL broker position: if every leg is flat, the combo
    already settled (a late fill, or expiration/assignment) -- finalize
    using the last real quote this process saw for it (pos.get(
    'last_cost_to_close'), set by check_exit on every successful read) so
    the ledger gets an honest (if unconfirmed-price) record instead of
    nothing (and returns False so the caller keeps retrying on later idle
    polls -- a real unresolved position needs an actual flatten, not a
    one-shot bookkeeping fix, and settlement/assignment processing can take
    a while after close). Returns True once every still-open symbol has
    been resolved (or there was nothing to do), so the caller can stop
    retrying for the rest of the day."""
    all_resolved = True
    for symbol, state in states.items():
        if not state.entered or state.closed or not state.position:
            continue
        if not state.entry_filled:
            # Entry itself was never confirmed filled -- there's no real position to close, so
            # _combo_is_flat would trivially read True here and (wrongly) look like a fully-decayed
            # winner worth the whole quoted credit. That's a different bug (a stale ENTRY, not
            # exit) and this function must not fabricate a P&L record for it -- leave it alone
            # (and don't count it against all_resolved; nothing here will ever self-resolve).
            continue
        pos = state.position
        legs = pos.get('legs')
        if not legs:
            continue
        credit_for_pnl = pos.get('filled_credit', pos.get('credit'))
        if credit_for_pnl is None:
            continue
        try:
            flat = _combo_is_flat(ib, legs)
        except Exception as e:
            log.error(f'{symbol}: finalize_stale_positions could not check broker position '
                      f'({type(e).__name__}: {e}); will retry next idle poll.')
            all_resolved = False
            continue
        if not flat:
            add_note(state, f'{symbol}: still entered/unclosed after market close and the broker position is '
                             f'still OPEN -- this needs a real flatten, not just a status fix; will keep '
                             f'rechecking.')
            all_resolved = False
            continue
        last_quote = pos.get('last_cost_to_close')
        exit_cost = last_quote if last_quote is not None else 0.0
        reason = (f'EOD force-resolve: broker-verified flat after close, no confirmed exit fill '
                  f'(last known cost-to-close {last_quote:.3f})' if last_quote is not None else
                  'EOD force-resolve: broker-verified flat after close, no quote ever seen for this '
                  'position -- assumed full decay (cost-to-close 0.0)')
        _finalize_exit(symbol, state, pos, credit_for_pnl, exit_cost, reason, confirmed=False)
    return all_resolved


def _record_live_ledger(symbol, state: DayState, pos, net_credit, exit_cost, pnl_dollar, reason, filled=True):
    """Realized-fill record, columns mirroring the backtest report's trade
    ledger (day, symbol, spot, EM%, strikes, net_credit, pnl_dollar/pct, exit)."""
    pnl_pct = (net_credit - exit_cost) / net_credit * 100 if net_credit else None
    record = {
        'ts': now_ny().strftime('%Y-%m-%d %H:%M:%S ET'),
        'day': (state.entry_time or now_ny()).strftime('%Y-%m-%d'),
        'symbol': symbol,
        'spot': state.spot_at_entry,
        'em_pct': state.em_pct,
        'short_call': pos['short_call'], 'long_call': pos['long_call'],
        'short_put': pos['short_put'], 'long_put': pos['long_put'],
        'net_credit': net_credit, 'exit_cost': exit_cost,
        'pnl_dollar': pnl_dollar, 'pnl_pct': pnl_pct,
        'hit_target': reason is not None and reason.startswith('zeroed out'),
        'exit_reason': reason, 'qty': pos['qty'], 'dry_run': bool(pos.get('dry_run')),
        'confirmed_filled': filled,
    }
    with open(LIVE_LEDGER_FILE, 'a') as f:
        f.write(json.dumps(record) + '\n')


def log_trade_event(event_type, symbol, day_str, data):
    """ic_trades_log.jsonl -- every signal generated, filled or not."""
    record = {
        'ts': now_ny().strftime('%Y-%m-%d %H:%M:%S ET'),
        'day': day_str, 'event': event_type, 'symbol': symbol, **data,
    }
    with open(TRADES_LOG_FILE, 'a') as f:
        f.write(json.dumps(record) + '\n')


# ---------------------------------------------------------------------------
# Status JSON (for the dashboard)
# ---------------------------------------------------------------------------
def serialize_state(sym, st: DayState, use_gex_map=USE_GEX):
    pos = None
    if st.position:
        credit = st.position.get('filled_credit', st.position.get('credit'))
        pos = {
            'short_call': st.position.get('short_call'), 'long_call': st.position.get('long_call'),
            'short_put': st.position.get('short_put'), 'long_put': st.position.get('long_put'),
            'qty': st.position.get('qty'), 'credit': credit,
            'theoretical_dollar': (credit or 0) * 100 * (st.position.get('qty') or 0),
            'exit_cost': st.position.get('exit_cost'), 'pnl_dollar': st.position.get('pnl_dollar'),
            'exit_reason': st.position.get('exit_reason'), 'entry_filled': st.entry_filled,
            'exit_filled': st.exit_filled, 'dry_run': bool(st.position.get('dry_run')),
        }
    return {
        'symbol': sym,
        'use_gex': use_gex_map[sym],
        'gex_last_value': st.gex_last_value,
        'gex_last_checked': st.gex_last_checked,
        'gex_cleared': st.gex_cleared,
        'gex_checkpoints_done': st.gex_checkpoint_idx,
        'gex_checkpoints_total': len(GEX_CHECKPOINTS),
        'gex_catchup': st.gex_catchup,
        'last_underlying': st.last_underlying,
        'spot_at_entry': st.spot_at_entry,
        'em_pct': st.em_pct,
        'entry_time': st.entry_time.strftime('%H:%M:%S') if st.entry_time else None,
        'day_skipped': st.day_skipped,
        'day_resolved': st.day_resolved,
        'entered': st.entered,
        'closed': st.closed,
        'open_spot': st.open_spot,
        'position': pos,
        'notes': st.notes,
    }


def write_status(connected, account, states, overlay_states=None, extra_note=None):
    payload = {
        'updated_at': now_ny().strftime('%Y-%m-%d %H:%M:%S ET'),
        'connected': connected,
        'dry_run': DRY_RUN,
        'account': account,
        'note': extra_note,
        'symbols': {sym: serialize_state(sym, st) for sym, st in states.items()},
        # Overlay (13:00 single-side) sleeve state, kept alongside but never merged into
        # 'symbols' above -- the two sleeves are independent positions, not one combined
        # view, and ic_dashboard.html pre-dates this key so it's additive, not a replacement.
        'overlay_symbols': {sym: serialize_state(sym, st, OVERLAY_USE_GEX) for sym, st in overlay_states.items()} if overlay_states else {},
    }
    tmp = STATUS_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(STATUS_FILE)


def main():
    missing = [sym for sym in SYMBOLS if sym not in WIDTH or sym not in CONTRACTS or sym not in USE_GEX
               or sym not in OVERLAY_USE_GEX or sym not in TRADING_CLASS or sym not in EXCHANGE]
    if missing:
        raise SystemExit(
            f'IC_SYMBOLS includes {missing}, which {"has" if len(missing)==1 else "have"} no entry in '
            f'WIDTH/CONTRACTS/USE_GEX/OVERLAY_USE_GEX/TRADING_CLASS/EXCHANGE -- add one before trading '
            f'{"it" if len(missing)==1 else "them"} (this strategy has only been backtested/validated for {sorted(WIDTH)}).'
        )
    log.info(f'Starting trade_ic bot. SYMBOLS={SYMBOLS} TRADING_MODE={TRADING_MODE} PORT={PORT} '
             f'DRY_RUN={DRY_RUN} SCALE_MULT={SCALE_MULT}')
    if not get_owl_token():
        log.warning(f'No OWL token found ({OWL_TOKEN_FILE} missing/empty and OWL_TOKEN env var unset) '
                    f'-- quotes/GEX/strikes will all stall.')
    states = {sym: DayState() for sym in SYMBOLS}
    overlay_states = {sym: DayState() for sym in SYMBOLS}
    current_trading_day = None
    stale_positions_finalized = False   # reset each new trading day; see finalize_stale_positions()

    def load_resolved_today_from_status(states_dict, overlay_dict):
        """Process restart recovers OPEN positions via reconcile_existing_positions (broker
        query), but a sleeve that was already fully resolved today -- e.g. manually closed
        outside the bot -- leaves no open broker position for that to find, so a fresh
        DayState() here would have closed=False and try_enter would fire again on the next
        GEX-positive checkpoint, re-entering a condor that already traded and closed today.
        Added 2026-12-08 after exactly that near-miss on a manual main-sleeve close. Only
        trusts STATUS_FILE when its 'updated_at' date is still today -- a stale file from a
        prior day must never suppress today's real entry decision."""
        if not STATUS_FILE.exists():
            return
        try:
            persisted = json.loads(STATUS_FILE.read_text())
        except Exception:
            return
        updated_at = persisted.get('updated_at', '')
        if not updated_at.startswith(now_ny().strftime('%Y-%m-%d')):
            return
        for key, states_map in (('symbols', states_dict), ('overlay_symbols', overlay_dict)):
            for sym, st in states_map.items():
                sym_persisted = persisted.get(key, {}).get(sym)
                if not sym_persisted:
                    continue

                # Always recover open_spot when we have it -- maybe_record_open_spot has no
                # memory of "already captured the real 09:30 open earlier today" across a
                # restart, and will otherwise re-capture whatever the CURRENT spot happens to
                # be as a bogus "open", producing a degenerate (open==spot) direction signal.
                # Confirmed live 2026-12-15: a restart at 13:34 ET did exactly this, entering
                # an unintended overlay position. Restoring the real value here closes that
                # hole regardless of what else below applies.
                persisted_open_spot = sym_persisted.get('open_spot')
                if persisted_open_spot is not None and st.open_spot is None:
                    st.open_spot = persisted_open_spot

                pos_persisted = sym_persisted.get('position') or {}
                if sym_persisted.get('closed'):
                    st.closed = True
                    st.entered = bool(sym_persisted.get('entered'))
                    st.entry_filled = bool(pos_persisted.get('entry_filled'))
                    st.exit_filled = bool(pos_persisted.get('exit_filled'))
                    log.info(f'{sym} [{key}]: startup recovery -- STATUS_FILE shows already closed today; '
                             f'not re-entering this sleeve.')
                elif sym_persisted.get('entered') and not pos_persisted.get('entry_filled'):
                    # Entry was attempted and the bot gave up after exhausting retries without
                    # ever actually filling (see try_enter_overlay's "Giving up for today" path)
                    # -- there's no real broker position for reconcile_existing_positions* to
                    # find, so it's safe to mark this sleeve done for today without blocking
                    # reconciliation of a genuinely still-open position (that case is NOT
                    # touched here: closed=False + entry_filled=True falls through, leaving
                    # state.entered=False so try_enter_overlay's own reconcile call still runs
                    # and finds/restores it normally, same as before this fix).
                    st.entered = True
                    log.info(f'{sym} [{key}]: startup recovery -- STATUS_FILE shows entry was attempted '
                             f'and abandoned (never filled) today; not retrying again.')

    load_resolved_today_from_status(states, overlay_states)
    write_status(False, None, states, overlay_states, extra_note='Connecting to TWS...')

    ib = None
    account = None

    try:
        while True:
            try:
                t = now_ny()

                if ib is None or not ib.isConnected():
                    try:
                        ib, account = connect()
                        write_status(True, account, states, overlay_states, extra_note='Connected.')
                    except Exception as e:
                        log.error(f'Connection failed: {e}; retrying in {RECONNECT_WAIT_SECS}s.')
                        write_status(False, None, states, overlay_states, extra_note=f'Connection failed: {e}; retrying...')
                        pytime.sleep(RECONNECT_WAIT_SECS)
                        continue

                if current_trading_day != t.date():
                    if current_trading_day is not None:
                        log.info(f'New trading day ({t.date()}); resetting {SYMBOLS} state (both sleeves).')
                        states = {sym: DayState() for sym in SYMBOLS}
                        overlay_states = {sym: DayState() for sym in SYMBOLS}
                    # else: first iteration after process start -- states were already
                    # freshly created (and startup-recovered from STATUS_FILE) above the
                    # loop; recreating them here would discard that recovery.
                    current_trading_day = t.date()
                    stale_positions_finalized = False

                is_market_hours = t.weekday() < 5 and t.time() <= MARKET_CLOSE
                if not is_market_hours:
                    if not stale_positions_finalized:
                        try:
                            main_resolved = finalize_stale_positions(ib, states)
                            overlay_resolved = finalize_stale_positions(ib, overlay_states)
                            stale_positions_finalized = main_resolved and overlay_resolved
                        except Exception as e:
                            log.error(f'finalize_stale_positions failed ({type(e).__name__}: {e}); '
                                      f'will retry next idle poll.')
                    write_status(True, account, states, overlay_states,
                                 extra_note=f'Outside regular trading hours ({t.strftime("%Y-%m-%d %H:%M")} ET) '
                                            f'-- idling, checking every {IDLE_POLL_SECS}s.')
                    ib.sleep(IDLE_POLL_SECS)
                    continue

                for sym in SYMBOLS:
                    st = states[sym]
                    if not (st.closed or st.day_skipped):
                        try:
                            try_enter(ib, sym, st)
                            check_exit(ib, sym, st)
                        except Exception as e:
                            log.error(f'{sym}: unhandled error in main-sleeve poll loop ({type(e).__name__}: {e}); continuing.')

                    ov = overlay_states[sym]
                    try:
                        maybe_record_open_spot(sym, ov)   # keeps trying from 09:30 regardless of entered/closed
                        if not (ov.closed or ov.day_skipped):
                            try_enter_overlay(ib, sym, ov)
                            check_exit_overlay(ib, sym, ov)
                    except Exception as e:
                        log.error(f'{sym}: unhandled error in overlay-sleeve poll loop ({type(e).__name__}: {e}); continuing.')

                    write_status(True, account, states, overlay_states)

                ib.sleep(POLL_SECS)
            except Exception as e:
                log.error(f'Unhandled error in main loop ({type(e).__name__}: {e}); continuing after {RECONNECT_WAIT_SECS}s.')
                pytime.sleep(RECONNECT_WAIT_SECS)
    except KeyboardInterrupt:
        log.info('Interrupted by user.')
        write_status(True, account, states, overlay_states, extra_note='Stopped by user.')
    finally:
        if ib is not None and ib.isConnected():
            ib.disconnect()
        log.info('Disconnected.')


if __name__ == '__main__':
    main()
