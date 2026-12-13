"""
Live (paper) execution of the ATR momentum breakout strategy ("mom10").

Originally matched the rules documented in "mom10 SPX multi-space stop-profit"
notes (cockpit_livebt.mom10_plan / cockpit_highedge, locked as of 2026-10-18)
exactly, and was reconciled against that live tool's trade history and its own
2-year backtest totals (see report_atrmom's footer: re-pricing the full
history on real NBBO got SPX n=435/win 80.5%/+$25,870 vs. the live tool's own
stated n=406/win 81.5%/+$24,720 -- within a few percent on every figure). As
of 2026-11-19 this runs a REFINED version found independently afterward
(signal + cost floor below) -- it is NOT the live tool's documented rule and
has NOT itself been reconciled against an external reference; see
report_atrmom's footer for the full comparison of both versions, all
NBBO-backtested over the same 2-year history:
  original (open(10:00), 0.3x, no cost floor): SPX +$25,870, QQQ -$1,163
  this version (close(10:00), 0.5x, SPX>=$10): SPX +$31,255, QQQ -$502

  ATR:      Wilder ATR(14) of 1-minute underlying true range, computed fresh
            each session from 09:30 through 10:02 ET (resets daily -- this is
            NOT a multi-day daily-bar ATR; that definition was tried first and
            reproduced almost no signals, which is how the mismatch against
            the live tool was first caught).
  Signal:   |close(10:03) - close(10:00)| >= 0.5 x that session's 1-min
            ATR(14) -- close, not open, of the 10:00 bar (changed 2026-11-19;
            see update_signal). Up move -> call. Down move -> put. Raising
            the threshold alone on the old open(10:00) definition does NOT
            reproduce this version's gain -- it's specific to the open->close
            substitution, not "a higher bar" in general (tested separately).
  Filter:   SPX only -- skip the entry if ask < SPX_MIN_COST ($10): a cost
            sweep found SPX's cheapest entries (low-ATR days, thin absolute
            dollar edge even when the relative 0.5x bar is cleared) are this
            signal's worst-performing slice. QQQ's own premiums never clear
            this range (avg ~$2), so it is never filtered by this rule.
  Entry:    ONLY inside the 10:04:00-10:09:00 ET window (starting at 10:04,
            matching the live tool's "10:04 entry" convention, widened to 5
            minutes on 2026-11-09 -- see ENTRY_WINDOW_END for why) --
            buy the ATM same-day-expiry option (nearest strike to spot),
            filled at the ask. Size = $1000 / (ask x 100), floored, minimum
            1 contract (ATM SPXW premium is usually already over $1000, so
            this is normally still 1 contract in practice). If the window
            passes with no fill (no signal yet, no usable quote, etc.),
            that symbol simply does not trade for the rest of the day --
            this is a strict window, not just an earliest-time floor like
            it used to be. The main loop polls every 2s (instead of the
            usual 15s) from 10:03:45 to 10:04:15 ET so entry isn't delayed
            up to a full 15s after the window opens.
  Exit:     A GTD (good-til-date, expiring 15:30 ET) LIMIT SELL at
            entry_price * 1.20 is placed on IBKR's books immediately after
            entry fills (2026-12-09) -- this rests on the exchange and fills
            on its own in real time whenever the bid reaches it, with NO
            dependence on this bot continuing to poll/run. The bot still
            needs to come back near/after 15:30 to notice an unfilled TP
            and flatten it at market (a clock-time condition isn't something
            IBKR can attach to a single static order), but that's a much
            lower bar than the old architecture's every-15s bid-polling for
            the entire holding period -- a bot crash, an expired OWL token,
            or a dropped connection mid-day no longer risks missing a real
            target fill, only delays this process's own bookkeeping of it.

  NOT implemented: the live mom10_plan notes describe an additional
  15:00-15:30 early-exit condition ("反向缠论背驰" -- a reversal/divergence
  pattern -- or a reversal in a separate "mom15" signal checked at 15:04)
  that can flatten the position before the 15:30 hard fallback. Neither of
  those two signals' exact definitions are available in this codebase, so
  this bot cannot replicate them -- it only does the simple 15:30 fallback
  flatten. This means it may hold a few minutes longer than the live tool
  on afternoon trades that would have exited early on a reversal signal.
  Flag this gap explicitly if the two are reconciled again.

Data sourcing (2026-11-04): order placement ALWAYS goes through IBKR --
that never changes. Market data (bars for the ATR/signal calc, option
chain/strikes, live quotes) comes from OWL instead of IBKR specifically
WHEN connected to an IBKR paper account -- the paper account's options
market-data entitlement has been flaky/unsubscribed in practice (confirmed:
IBKR error 10090/10167 on the paper account, while the same contract's
quote worked fine both via OWL and via a diagnostic connection to the live
IBKR account). When NOT a paper account (the live-account diagnostic path,
which only runs with DRY_RUN=True since real orders always hard-require a
paper account -- see below), IBKR's own market data is used instead, since
that was confirmed working directly on the live account. In short:
  paper account  -> OWL for data, IBKR for orders
  live account (DRY_RUN=True diagnostics only) -> IBKR for everything, no orders
A prior version depended on OWL for everything and got silently broken when
its JWT token expired mid-session with no warning; that risk still exists
here, just narrowed to the paper-trading path (which is also the only path
that actually places orders) -- a stale/expired OWL token now surfaces as
loud failed-bars errors in the log rather than a quiet stall, since bars
fetch happens every poll cycle and raises immediately on a 401.

Completed trades (entry fully filled through exit fully filled) are
appended to live_trades.csv in this directory, in the same shape as the
backtest's trade records (day, symbol, right, entry_price, exit_price,
pnl_pct, pnl_dollar, hit_target, contracts) so report_atrmom's "Live
Trading Ledger" section can render them with the same code path as the
backtest ledger. build_live_ledger_json.py turns that CSV into the JSON the
report embeds.

Safety:
  - TRADING_MODE (env var, 'paper' default or 'live') picks the TWS port (7497/7496) and
    is checked against the actual connected account in BOTH directions in connect() --
    paper mode refuses anything but a "D..." account (matches the live tool's own stated
    hard gate: "mom10 模式只在 paper 账户开仓"), live mode refuses a "D..." account. DRY_RUN
    is a separate, independent gate on top of that -- TRADING_MODE=live alone never places
    an order; DRY_RUN=False is still required too.
  - DRY_RUN=False (2026-11-04): this bot now places real orders (paper or live, per
    TRADING_MODE) and waits for actual fills rather than only logging intent.
  - One entry per symbol per day, tracked in-memory (re-derivable from
    today's bars on restart, since the signal rule is deterministic).

Run: python3 trade_mom10.py   (foreground; logs to stdout and trade_mom10.log)
"""
import csv
import json
import logging
import os
import sys
import time as pytime
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from ib_insync import IB, Index, Stock, Option, LimitOrder, MarketOrder

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
# TRADING_MODE is the one switch for going live: edit config.py at the repo root
# (shared by all 4 bots) and restart. It drives the TWS port (7497 paper / 7496 live),
# the account-type check in connect() (bidirectional -- paper mode refuses anything but
# a "D..." account, live mode refuses a "D..." account), and USE_OWL_DATA's starting
# preference (live mode prefers IBKR's own data, falling back to OWL only if that doesn't
# check out -- see connect()). DRY_RUN stays a separate, independent gate: TRADING_MODE=live
# alone does not place real orders, DRY_RUN=False is still required on top of it, so going
# live is never a one-variable accident.
TRADING_MODE = config.TRADING_MODE.strip().lower()
if TRADING_MODE not in ('paper', 'live'):
    raise SystemExit(f"TRADING_MODE must be 'paper' or 'live', got {TRADING_MODE!r}")

# DRY_RUN is independently configurable, same as TRADING_MODE -- edit config.py and restart.
DRY_RUN = bool(config.DRY_RUN)
HOST = '127.0.0.1'
PORT = 7496 if TRADING_MODE == 'live' else 7497   # 7497 = TWS paper port, 7496 = TWS live port.
CLIENT_ID = 43             # distinct from trade_fade.py (42), trade_ic.py (44), credit_spread/paper_trade.py (91)
# Tag on every order this bot places, and the ONLY thing reconcile_existing_positions()
# trusts to decide a position is ours. The account runs multiple strategies against
# the same SPX/QQQ 0DTE universe (trade_fade, trade_ic, credit_spread/paper_trade) --
# without this, reconcile's "any long option on this symbol+expiry" would also sweep
# up e.g. trade_fade's long protective leg (a credit spread's long leg is also a
# positive/long position, same shape as mom10's naked long) and mismanage it under
# mom10's own target/flatten rules.
ORDER_REF = 'mom10'
# Per-strategy sizing multiplier -- set MOM10_SCALE in config.py (repo root) to scale this
# strategy's position size up or down relative to its normal $1000/trade sizing without touching code.
# 1.0 = unchanged, 0.5 = half size, 0 = scaled off entirely (signals still logged, no orders placed).
# See config.py for how this is set across all 4 bots at once.
SCALE_MULT = float(getattr(config, 'MOM10_SCALE', 1.0))
# Which underlyings this instance trades -- set MOM10_SYMBOLS in config.py (comma-separated)
# to override, e.g. 'SPX,QQQ' to run both. Defaults to SPX only (2026-11-21) -- QQQ's own
# NBBO-backtested numbers are still net negative at this signal (-$502, see module header),
# so it isn't part of the default book; opt it back in explicitly when wanted. Note:
# SPX_MIN_COST below is intentionally still SPX-only regardless of this list (it's a real
# finding specific to SPX's premium distribution, not a generic per-symbol parameter); a
# symbol other than SPX/QQQ works through the same ATM/ATR-generic code paths but has not
# itself been backtested -- everything here was only ever validated on SPX and QQQ.
SYMBOLS = tuple(s.strip().upper() for s in config.MOM10_SYMBOLS.split(',') if s.strip())
if not SYMBOLS:
    raise SystemExit('MOM10_SYMBOLS resolved to an empty list -- need at least one symbol.')

NY = ZoneInfo('America/New_York')
ATR_PERIOD = 14
ATR_WINDOW_START = dtime(9, 30)
ATR_WINDOW_END = dtime(10, 2)     # ATR computed from bars in [09:30, 10:02]
SIGNAL_BAR_OPEN = dtime(10, 0)
SIGNAL_BAR_CLOSE = dtime(10, 3)
ENTRY_WINDOW_START = dtime(10, 4, 0)    # entry only fires inside [START, END) ET --
ENTRY_WINDOW_END = dtime(10, 9, 0)      # 5 minutes starting at 10:04 (2026-11-09: widened from a
                                         # 1-minute window -- each fill attempt waits up to
                                         # FILL_TIMEOUT_SECS=30s before retrying, and on 2026-11-09
                                         # both SPX and QQQ had valid signals, submitted real orders,
                                         # but neither fill confirmed within 30s; by the time the loop
                                         # came back to retry, the 1-minute window had already closed
                                         # and both symbols gave up for the day with no position taken.
                                         # 5 minutes leaves room for several retries past a slow/no-ack
                                         # paper fill before conceding the signal for the day.)
TIGHT_POLL_START = dtime(10, 3, 45)     # still poll tightly right at the window's open so an
TIGHT_POLL_END = dtime(10, 4, 15)       # entry isn't needlessly delayed up to a full 15s into it
TIGHT_POLL_SECS = 2
ATR_MULT = 0.5             # 2026-11-19: raised from 0.3 as part of the refined signal (see update_signal)
TARGET_MULT = 1.20
SPX_MIN_COST = 10.0         # 2026-11-19: SPX-only entry floor (skip if ask < $10) -- a cost sweep found
                            # SPX's cheapest entries (low-ATR days) are this signal's worst-performing
                            # slice; dropping them took SPX from +$26,550 to +$31,255 (NBBO-backtested,
                            # full 2yr history), profit factor 1.35->1.49. QQQ's own premiums never
                            # clear this range (avg ~$2) so it isn't filtered at all.
TRADE_DOLLARS = 1000
EOD_FLATTEN_TIME = dtime(15, 30)   # matches documented 15:30 hard fallback
MARKET_CLOSE = dtime(16, 0)
POLL_SECS = 120            # 2026-12-09: relaxed from 15s now that the +20% target is a resting
                           # GTD limit order (see place_take_profit) instead of something this loop
                           # has to catch by polling a quote -- this cadence now only needs to be
                           # fast enough to notice a TP fill for bookkeeping and to not overshoot
                           # EOD_FLATTEN_TIME by much, neither of which needs 15s precision.
IDLE_POLL_SECS = 300       # how often to check in while outside market hours
RECONNECT_WAIT_SECS = 60   # backoff between reconnect attempts if TWS drops or isn't reachable
FILL_TIMEOUT_SECS = 30
STATUS_FILE = Path(__file__).parent / 'status_mom10.json'
LIVE_TRADES_CSV = Path(__file__).parent / 'live_trades.csv'

OWL_TOKEN_PATH = config.OWL_TOKEN_FILE   # shared by all 4 bots -- see config.py at repo root
OWL_BASE = 'https://owl-336052484516.us-central1.run.app'

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[logging.FileHandler('trade_mom10.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('mom10')

# Set once in main() right after connect() determines account type. When
# True, bars/strikes/quotes come from OWL; IBKR is still used for orders
# regardless of this flag.
USE_OWL_DATA = False


@dataclass
class DayState:
    atr_val: float = None
    atr_ready: bool = False
    signal_resolved: bool = False   # we've evaluated the 10:00->10:03 signal (fired or not)
    right: str = None               # 'C' | 'P' | None
    entered: bool = False
    entry_window_missed: bool = False
    # List, not a single dict: normally holds at most 1 entry (one per symbol
    # per day), but reconcile_existing_positions() can find more than one
    # already open in the account (e.g. left behind by a prior instance that
    # restarted and re-entered before this strict entry window existed) --
    # every one of those needs its own exit management, not just the first.
    positions: list = field(default_factory=list)
    closed: bool = False     # True once `entered` and every position has exited
    last_quote_note: str = None
    last_underlying: float = None
    notes: list = field(default_factory=list)


def add_note(state: DayState, msg: str, max_len=12):
    state.notes.append((now_ny().strftime('%H:%M:%S'), msg))
    if len(state.notes) > max_len:
        state.notes.pop(0)


def now_ny():
    return datetime.now(NY)


def connect():
    global USE_OWL_DATA
    ib = IB()
    ib.connect(HOST, PORT, clientId=CLIENT_ID, readonly=False)
    accounts = ib.managedAccounts()
    log.info(f'Connected. Managed accounts: {accounts}')
    is_paper = bool(accounts) and all(a.startswith('D') for a in accounts)

    # Bidirectional: TRADING_MODE declares intent, the actual connected account must match
    # it in EITHER direction, so a stale/misconfigured TRADING_MODE fails loudly instead of
    # silently running the wrong logic against the wrong book.
    if TRADING_MODE == 'paper' and not is_paper:
        ib.disconnect()
        raise SystemExit(
            f'SAFETY ABORT: TRADING_MODE=paper but account(s) {accounts} do not look like '
            f'IBKR paper accounts (expected all to start with "D"). Refusing to proceed.'
        )
    if TRADING_MODE == 'live' and is_paper:
        ib.disconnect()
        raise SystemExit(
            f'SAFETY ABORT: TRADING_MODE=live but account(s) {accounts} look like a paper '
            f'account (starts with "D"). Refusing to proceed -- either TRADING_MODE or the '
            f'TWS session you connected to is misconfigured.'
        )
    if TRADING_MODE == 'live':
        log.warning('=' * 70)
        log.warning(f'LIVE ACCOUNT CONNECTED: {accounts}  (TRADING_MODE=live)')
        log.warning(f'DRY_RUN={DRY_RUN}  -- {"no orders will be placed" if DRY_RUN else "REAL ORDERS WILL BE PLACED"}')
        log.warning('=' * 70)

    if TRADING_MODE == 'paper':
        log.info('Paper-account check passed.')
        ib.reqMarketDataType(3)  # delayed fallback for unsubscribed live feeds
        log.info('Market data type set to delayed (3) as fallback.')
        USE_OWL_DATA = True
    else:
        if DRY_RUN:
            log.warning(
                f'Connected to a NON-paper account ({accounts}) while DRY_RUN=True. '
                f'Diagnostics only -- no order will be placed in this mode.'
            )
        ib.reqMarketDataType(1)  # live account: real entitlements, not the paper fallback
        log.info('Market data type set to live (1) -- using real entitlements on this account.')
        # Prefer IBKR's own market data in live mode -- OWL stays the fallback, not the
        # default, since a live account (unlike paper) should actually have real option
        # entitlements. Probe with a real quote rather than trusting reqMarketDataType(1)
        # alone (that call succeeds regardless of whether any data actually arrives).
        try:
            probe = Index('SPX', 'CBOE', 'USD')
            ib.qualifyContracts(probe)
            ticker = ib.reqMktData(probe, '', False, False)
            ib.sleep(2)
            has_data = ticker.last == ticker.last or ticker.close == ticker.close  # not NaN
            ib.cancelMktData(probe)
            USE_OWL_DATA = not has_data
            log.info(f'Live-account IBKR market data check {"passed" if has_data else "FAILED"} -- '
                     f'USE_OWL_DATA={USE_OWL_DATA}.')
        except Exception as e:
            USE_OWL_DATA = True
            log.warning(f'Live-account IBKR market data probe failed ({e}) -- falling back to OWL.')
    return ib, is_paper


# ---------------------------------------------------------------------------
# IBKR data path (used when NOT a paper account -- i.e. the DRY_RUN-only
# live-account diagnostic path, where IBKR's own data is confirmed to work)
# ---------------------------------------------------------------------------
def underlying_contract(ib, symbol):
    if symbol == 'SPX':
        c = Index('SPX', 'CBOE', 'USD')
    else:
        c = Stock(symbol, 'SMART', 'USD')
    ib.qualifyContracts(c)
    return c


def ib_bars(ib, underlyings, symbol):
    bars = ib.reqHistoricalData(
        underlyings[symbol], endDateTime='', durationStr='1 D', barSizeSetting='1 min',
        whatToShow='TRADES', useRTH=True, formatDate=2, keepUpToDate=False,
    )
    out = []
    for b in bars:
        d = b.date
        d = d.replace(tzinfo=NY) if d.tzinfo is None else d.astimezone(NY)
        out.append({'t': d, 'o': b.open, 'h': b.high, 'l': b.low, 'c': b.close})
    return out


def ib_strikes(ib, symbol, trading_class):
    underlying = underlying_contract(ib, symbol)
    chains = ib.reqSecDefOptParams(underlying.symbol, '', underlying.secType, underlying.conId)
    chain = next((c for c in chains if c.tradingClass == trading_class), None)
    if chain is None:
        raise RuntimeError(f'No option chain found for {symbol} tradingClass={trading_class}')
    return sorted(chain.strikes)


def ib_quote(ib, symbol, trading_class, expiry, strike, right, timeout=8):
    c = build_option(symbol, trading_class, expiry, strike, right)
    ib.qualifyContracts(c)
    ticker = ib.reqMktData(c, '', False, False)
    deadline = pytime.time() + timeout
    while pytime.time() < deadline:
        ib.sleep(0.5)
        if ticker.bid is not None and ticker.ask is not None and ticker.bid > 0 and ticker.ask > 0:
            break
    bid = ticker.bid if ticker.bid and ticker.bid > 0 else None
    ask = ticker.ask if ticker.ask and ticker.ask > 0 else None
    ib.cancelMktData(c)
    return {'bid': bid, 'ask': ask, 'contract': c}


# ---------------------------------------------------------------------------
# OWL data path (used when connected to the IBKR paper account -- see
# module docstring for why)
# ---------------------------------------------------------------------------
def _owl_get(path, retries=2, timeout=15):
    token = OWL_TOKEN_PATH.read_text().strip()  # re-read each call: picks up a refreshed token without a restart
    url = f'{OWL_BASE}{path}'
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
    last_err = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            last_err = f'HTTP {e.code}: {e.read().decode(errors="replace")}'
        except Exception as e:
            last_err = str(e)
        pytime.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f'OWL GET {path} failed after {retries} attempts: {last_err}')


def owl_bars(symbol, day_str):
    """limit=1000: the endpoint defaults to ~100 bars (only the END of the
    range) and QQQ's bars include pre/post-market ticks (~941 bars/day), so
    anything under ~1000 silently drops the 09:30 regular-session open."""
    data = _owl_get(f'/api/v1/user/bars?symbol={symbol}&period=1m&from={day_str}&to={day_str}&limit=1000')
    out = []
    for b in data.get('bars', []):
        t = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        out.append({'t': t, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c']})
    out.sort(key=lambda b: b['t'])
    return out


def owl_chain(underlying, expiry_str):
    data = _owl_get(f'/api/v1/user/options/chain?underlying={underlying}&expiry={expiry_str}')
    return data.get('contracts', []), data.get('spot')


def owl_quote(occ_sym, retries=2, timeout=8):
    try:
        data = _owl_get(f'/api/v1/user/market/quote/{occ_sym}', retries=retries, timeout=timeout)
    except Exception as e:
        log.warning(f'owl_quote({occ_sym}) failed: {e}')
        return {'bid': None, 'ask': None}
    bid, ask = data.get('bid'), data.get('ask')
    bid = bid if bid and bid > 0 else None
    ask = ask if ask and ask > 0 else None
    return {'bid': bid, 'ask': ask}


def occ_symbol(symbol, trading_class, expiry_yyyymmdd, strike, right):
    yymmdd = expiry_yyyymmdd[2:]
    return f'O:{trading_class}{yymmdd}{right}{int(round(strike * 1000)):08d}'


# ---------------------------------------------------------------------------
# Shared strategy logic (data-source agnostic)
# ---------------------------------------------------------------------------
def compute_atr(bars):
    """Wilder ATR(ATR_PERIOD) over 1-min true range, bars already filtered to
    the ATR window. Returns None if not enough bars yet."""
    if len(bars) < ATR_PERIOD:
        return None
    trs = []
    prev_close = None
    for b in bars:
        if prev_close is None:
            tr = b['h'] - b['l']
        else:
            tr = max(b['h'] - b['l'], abs(b['h'] - prev_close), abs(b['l'] - prev_close))
        trs.append(tr)
        prev_close = b['c']
    atr = sum(trs[:ATR_PERIOD]) / ATR_PERIOD
    for tr in trs[ATR_PERIOD:]:
        atr = (atr * (ATR_PERIOD - 1) + tr) / ATR_PERIOD
    return atr


def update_signal(state: DayState, bars):
    if not bars:
        return
    state.last_underlying = bars[-1]['c']
    if state.signal_resolved:
        return

    atr_bars = [b for b in bars if ATR_WINDOW_START <= b['t'].time() <= ATR_WINDOW_END]
    if not state.atr_ready:
        atr = compute_atr(atr_bars)
        if atr is not None:
            state.atr_val = atr
            state.atr_ready = True
            msg = f'ATR(14) ready: {atr:.2f} (from {len(atr_bars)} bars, 09:30-10:02)'
            log.info(msg)
            add_note(state, msg)

    if not state.atr_ready:
        return

    bar_open = next((b for b in bars if b['t'].time() == SIGNAL_BAR_OPEN), None)
    bar_close = next((b for b in bars if b['t'].time() == SIGNAL_BAR_CLOSE), None)
    if bar_open is None or bar_close is None:
        return

    # 2026-11-19: close(10:00), not open(10:00) -- the "refined" signal from
    # report_atrmom (found investigating the 2026-10-22 SPX loss): combined
    # with ATR_MULT=0.5 below, NBBO-backtests better on both symbols than the
    # original open(10:00)/0.3x rule. Raising the threshold alone on the old
    # open(10:00) definition does NOT reproduce this gain (tested separately
    # and found worse than the 0.3x baseline) -- the improvement is specific
    # to this open->close substitution, not "a higher bar" in general.
    disp = bar_close['c'] - bar_open['c']
    threshold = ATR_MULT * state.atr_val
    state.signal_resolved = True
    if abs(disp) < threshold:
        msg = f'No signal: |disp|={abs(disp):.2f} < {ATR_MULT}xATR={threshold:.2f}'
        log.info(msg)
        add_note(state, msg)
    else:
        state.right = 'C' if disp > 0 else 'P'
        msg = f'SIGNAL: disp={disp:+.2f} vs threshold={threshold:.2f} -> {"CALL" if disp>0 else "PUT"}'
        log.info(msg)
        add_note(state, msg)


def nearest_strike(strikes, target):
    return min(strikes, key=lambda s: abs(s - target))


def build_option(symbol, trading_class, expiry, strike, right):
    exchange = 'CBOE' if symbol == 'SPX' else 'SMART'
    return Option(symbol, expiry, strike, right, exchange, tradingClass=trading_class, currency='USD', multiplier='100')


def wait_fill(ib, trade, timeout=FILL_TIMEOUT_SECS):
    """Block (via ib.sleep, so IBKR events keep pumping) until the order is
    Filled or we give up. Returns avgFillPrice, or None if not filled."""
    deadline = pytime.time() + timeout
    while pytime.time() < deadline:
        ib.sleep(0.5)
        status = trade.orderStatus.status
        if status == 'Filled':
            return trade.orderStatus.avgFillPrice
        if status in ('Cancelled', 'ApiCancelled', 'Inactive'):
            return None
    return None


def append_live_trade(record):
    write_header = not LIVE_TRADES_CSV.exists()
    with open(LIVE_TRADES_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(record.keys()))
        if write_header:
            w.writeheader()
        w.writerow(record)


def try_enter(ib, symbol, state: DayState):
    if state.entered or state.entry_window_missed or state.right is None:
        return
    now_t = now_ny().time()
    if now_t < ENTRY_WINDOW_START:
        return
    if now_t > ENTRY_WINDOW_END:
        state.entry_window_missed = True
        msg = (f'{symbol}: entry window {ENTRY_WINDOW_START.strftime("%H:%M:%S")}-'
               f'{ENTRY_WINDOW_END.strftime("%H:%M:%S")} ET missed (first checked at {now_t.strftime("%H:%M:%S")}); '
               f'no entry today.')
        log.warning(msg)
        add_note(state, msg)
        return

    # Re-check real broker state before ever submitting a new order, not just once after a
    # single failed wait_fill via _check_real_fill below. Confirmed live on 2026-11-10 (same
    # bug, found in trade_fade.py): IBKR's cancelOrder isn't instantaneous -- a resting order
    # can still match several minutes after we gave up and cancelled it, well past any short
    # post-submission check window. Without this, a poll that still sees entered=False can
    # submit another order on top of one that might yet land for real.
    if not DRY_RUN:
        reconcile_existing_positions(ib, {symbol: state}, now_ny().strftime('%Y-%m-%d'))
        if state.entered:
            return

    trading_class = 'SPXW' if symbol == 'SPX' else symbol
    today = now_ny()
    expiry_compact = today.strftime('%Y%m%d')
    expiry_dash = today.strftime('%Y-%m-%d')

    if USE_OWL_DATA:
        right_type = 'call' if state.right == 'C' else 'put'
        try:
            contracts, spot = owl_chain(symbol, expiry_dash)
        except Exception as e:
            log.error(f'{symbol}: failed to fetch OWL chain ({e}); will retry next poll.')
            return
        same_type = [c for c in contracts if c['type'] == right_type]
        if not same_type:
            log.error(f'{symbol}: OWL chain returned no {right_type} contracts for {expiry_dash}; will retry.')
            return
        ref_spot = spot or state.last_underlying
        if ref_spot is None:
            return
        chosen = min(same_type, key=lambda c: abs(c['strike'] - ref_spot))
        strike, ask, bid = chosen['strike'], chosen['ask'], chosen['bid']
        qnote = f'{chosen["occ"]} bid={bid} ask={ask}'
    else:
        spot = state.last_underlying
        if spot is None:
            return
        try:
            strikes = ib_strikes(ib, symbol, trading_class)
        except Exception as e:
            log.error(f'{symbol}: failed to fetch strikes ({e}); will retry next poll.')
            return
        strike = nearest_strike(strikes, spot)
        q = ib_quote(ib, symbol, trading_class, expiry_compact, strike, state.right)
        ask, bid = q['ask'], q['bid']
        qnote = f'{strike}{state.right} bid={bid} ask={ask}'

    log.info(f'{symbol}: {qnote}')
    state.last_quote_note = qnote

    if not ask or ask <= 0:
        msg = f'{symbol}: no usable ask yet; will retry.'
        log.warning(msg)
        add_note(state, 'Waiting on quote: ' + qnote)
        return

    if symbol == 'SPX' and ask < SPX_MIN_COST:
        msg = f'{symbol}: ask {ask:.2f} < ${SPX_MIN_COST:.0f} floor (low-ATR day) -- skipping entry for today.'
        log.info(msg)
        add_note(state, msg)
        # No position was ever opened, so mark both flags directly rather than
        # going through the normal entered-but-not-yet-closed state: entered=True
        # alone (with positions still empty) would make check_exit's very first
        # guard clause return immediately forever without ever setting closed=True,
        # leaving this symbol polled pointlessly for the rest of the day.
        state.entered = True
        state.closed = True
        return

    base_contracts_n = max(1, int(TRADE_DOLLARS // (ask * 100)))
    contracts_n = 0 if SCALE_MULT <= 0 else max(1, round(base_contracts_n * SCALE_MULT))
    if contracts_n == 0:
        msg = f'{symbol}: SCALE_MULT={SCALE_MULT} -- strategy scaled off, skipping entry (signal still logged).'
        log.info(msg)
        add_note(state, msg)
        return

    msg = (f'{symbol}: ENTRY SIGNAL right={state.right} strike={strike} ask={ask:.2f} '
           f'contracts={contracts_n}x cost=${ask*100*contracts_n:.0f}')
    log.info(msg)
    add_note(state, msg)

    if DRY_RUN:
        dmsg = f'[DRY RUN] Would BUY {contracts_n}x {symbol} {strike}{state.right} @ ~{ask:.2f} ask. No order placed.'
        log.info(dmsg)
        add_note(state, dmsg)
        state.entered = True
        state.positions.append({'strike': strike, 'right': state.right, 'qty': contracts_n,
                                 'entry_price': ask, 'dry_run': True})
        return

    c = build_option(symbol, trading_class, expiry_compact, strike, state.right)
    try:
        ib.qualifyContracts(c)
    except Exception as e:
        log.error(f'{symbol}: IBKR contract qualification failed ({e}); will retry next poll.')
        return

    order = LimitOrder('BUY', contracts_n, ask)
    order.tif = 'DAY'   # explicit -- an unset TIF lets TWS's account-level order preset silently
                         # override it, which surfaces as Error 10349 and an outright cancel rather
                         # than a benign log line (same fix already applied to trade_ic.py 2026-11-24).
    order.orderRef = ORDER_REF
    trade = ib.placeOrder(c, order)
    log.info(f'{symbol}: entry order submitted ({contracts_n}x @ {ask:.2f} limit), waiting for fill...')
    fill_price = wait_fill(ib, trade)
    if fill_price is None:
        # Local status says not filled -- but this exact class of order has shown false
        # "Cancelled" reports before (Error 10349 TIF-preset notice) while actually filling
        # on IBKR's side. Verify against the real executions ledger before retrying, or this
        # retry loop can accumulate real duplicate positions. Confirmed live on 2026-11-10:
        # this exact gap let a single CALL signal retry 14x over the (recently-widened)
        # 5-minute entry window, of which 4 attempts actually filled for real -- a 4-contract
        # position instead of the intended 1, because nothing checked the broker before
        # cancelling-and-retrying.
        ib.sleep(2)
        real_fill = _check_real_fill(ib, c.conId)
        if real_fill is not None:
            fill_qty, fill_avg_price = real_fill
            log.warning(f'{symbol}: order status said not filled (local={trade.orderStatus.status}) but the '
                        f'broker execution ledger shows a real fill ({fill_qty:.0f}x @ {fill_avg_price:.2f}) -- '
                        f'using that, NOT submitting a duplicate order.')
            # That real fill can be PARTIAL -- the original order may still have quantity
            # resting/working at the broker, which can fill later with nothing here ever
            # accounting for it (same gap confirmed live on trade_fade.py 2026-11-16: a
            # partial match got locked in as final while the remainder kept filling
            # unmanaged). Cancel whatever's left -- but the cancel doesn't take effect
            # instantly, and the last resting lot(s) can still complete in that gap
            # (confirmed live on trade_fade.py 2026-11-18: cancelOrder fired right as the
            # last lot filled anyway, so the qty snapshot taken before the cancel undercounted
            # the real position). Wait for the order to actually report nothing left resting
            # before trusting any quantity, then take one final authoritative read.
            try:
                ib.cancelOrder(order)
            except Exception:
                pass
            for _ in range(10):  # ~10s cap; remaining=0 usually lands within 1-2s of the cancel
                if trade.orderStatus.remaining == 0:
                    break
                ib.sleep(1)
            else:
                log.warning(f'{symbol}: order still shows remaining={trade.orderStatus.remaining} '
                            f'~10s after cancel -- proceeding with one more real-fill check anyway, '
                            f'but this may still be racing.')
            recheck = _check_real_fill(ib, c.conId)
            if recheck is not None and recheck[0] > fill_qty:
                log.warning(f'{symbol}: final check after cancel shows a bigger real fill than first seen '
                            f'({recheck[0]:.0f}x @ {recheck[1]:.2f} vs {fill_qty:.0f}x @ {fill_avg_price:.2f}) -- '
                            f'the cancel lost the race; using the larger confirmed quantity.')
                fill_qty, fill_avg_price = recheck
            state.entered = True
            tp_trade = place_take_profit(ib, symbol, c, fill_qty, fill_avg_price * TARGET_MULT, today.strftime('%Y-%m-%d'))
            state.positions.append({'contract': c, 'qty': fill_qty, 'entry_price': fill_avg_price, 'right': state.right,
                                     'strike': strike, 'entry_time': now_ny().strftime('%H:%M:%S'), 'day': today.strftime('%Y-%m-%d'),
                                     'tp_trade': tp_trade})
            add_note(state, f'Entry filled (broker-verified) @ {fill_avg_price:.2f}')
            return
        log.error(f'{symbol}: entry order did not fill within {FILL_TIMEOUT_SECS}s '
                   f'(status={trade.orderStatus.status}); leaving unentered, will retry next poll.')
        try:
            ib.cancelOrder(order)
        except Exception:
            pass
        return

    log.info(f'{symbol}: ENTRY FILLED {contracts_n}x {symbol} {strike}{state.right} @ {fill_price:.2f}')
    add_note(state, f'Entry filled @ {fill_price:.2f}')
    state.entered = True
    tp_trade = place_take_profit(ib, symbol, c, contracts_n, fill_price * TARGET_MULT, today.strftime('%Y-%m-%d'))
    state.positions.append({'contract': c, 'qty': contracts_n, 'entry_price': fill_price, 'right': state.right,
                             'strike': strike, 'entry_time': now_ny().strftime('%H:%M:%S'), 'day': today.strftime('%Y-%m-%d'),
                             'tp_trade': tp_trade})


def _gtd_string(day_str, cutoff_time):
    """IBKR's goodTillDate, as UTC in 'yyyymmdd-HH:mm:ss' form (the dash-separated UTC
    notation TWS's own Error 343 message documents as an alternative to the 'yyyymmdd
    HH:mm:ss {TimeZone}' form). Confirmed live 2026-12-10: the 'US/Eastern' timezone-name
    form was rejected outright with Error 343 ("date, time, or time-zone entered is
    invalid"), silently killing the take-profit order at submission with no fill and no
    further polling to catch it -- the position then ran unmanaged (the resting order was
    assumed to be "on the books" per the log line right after placing it) until the 15:30
    EOD fallback, well past where the +20% target should have closed it. Converting to UTC
    up front sidesteps whatever in this TWS build doesn't like the named-timezone form."""
    year, month, day = (int(x) for x in day_str.split('-'))
    local_dt = datetime(year, month, day, cutoff_time.hour, cutoff_time.minute, cutoff_time.second, tzinfo=NY)
    utc_dt = local_dt.astimezone(ZoneInfo('UTC'))
    return utc_dt.strftime('%Y%m%d-%H:%M:%S')


def round_to_tick(price):
    """US listed equity/index options trade in $0.05 increments below $3.00 and $0.10 at/above
    it (SPX/SPXW included). Confirmed live 2026-12-11: entry_price*TARGET_MULT (28.80*1.20=
    34.56) isn't a valid tick, and TWS's Error 110 ("price does not conform to the minimum
    price variation") rejected the take-profit order at submission -- same root cause
    already fixed this way in ic/trade_ic.py and credit_spread/trade_ivp_BS.py, missed here
    when this bot's own take-profit order was added. Unlike Error 343 (goodTillDate format),
    this one leaves the order stuck at 'PendingSubmit' forever rather than transitioning to
    'Cancelled' -- see the PendingSubmit staleness check below, which is the other half of
    this fix."""
    tick = 0.10 if abs(price) >= 3 else 0.05
    return round(round(price / tick) * tick, 2)


def place_take_profit(ib, symbol, contract, qty, target_price, day_str):
    """Place the resting GTD limit sell that does the +20% target exit on its
    own, in real time, independent of this process continuing to run. Expires
    at EOD_FLATTEN_TIME (15:30) -- if nothing fills by then, IBKR cancels it
    on its own, though check_exit_one doesn't rely on that and will cancel
    explicitly too before flattening, same belt-and-suspenders pattern as
    everywhere else in this file.

    Verifies the order actually went live rather than trusting placeOrder() not
    raising -- confirmed live 2026-12-10 that a malformed goodTillDate got the order
    rejected (Error 343) and cancelled in the same second it was submitted, with
    nothing here noticing; the position then ran completely unmanaged until the
    15:30 EOD fallback, well past where it should have hit its +20% target. One
    retry with a fresh order is attempted if the first comes back dead; if that
    also fails, the caller gets the (dead) trade back and check_exit_one's own
    dead-TP detection is the last line of defense."""
    tick_price = round_to_tick(target_price)
    order = LimitOrder('SELL', qty, tick_price)
    order.tif = 'GTD'
    order.goodTillDate = _gtd_string(day_str, EOD_FLATTEN_TIME)
    order.orderRef = ORDER_REF
    trade = ib.placeOrder(contract, order)
    ib.sleep(1.5)
    # 'PendingSubmit' still stuck after 1.5s is just as dead as an explicit Cancelled --
    # confirmed live 2026-12-11: Error 110 (bad tick) rejected an order instantly but it
    # never transitioned past PendingSubmit for the rest of the day, so a status-equality
    # check alone would have missed it (and did, before this fix).
    if trade.orderStatus.status in ('Cancelled', 'ApiCancelled', 'Inactive', 'PendingSubmit'):
        log.error(f'{symbol}: take-profit GTD order came back {trade.orderStatus.status} '
                  f'(still stuck, not yet accepted) after submission (price={tick_price}, '
                  f'goodTillDate={order.goodTillDate!r}) -- retrying once with a fresh order.')
        try:
            ib.cancelOrder(order)
        except Exception:
            pass
        order2 = LimitOrder('SELL', qty, tick_price)
        order2.tif = 'GTD'
        order2.goodTillDate = _gtd_string(day_str, EOD_FLATTEN_TIME)
        order2.orderRef = ORDER_REF
        trade = ib.placeOrder(contract, order2)
        ib.sleep(1.5)
        if trade.orderStatus.status in ('Cancelled', 'ApiCancelled', 'Inactive', 'PendingSubmit'):
            log.error(f'{symbol}: take-profit GTD retry ALSO came back {trade.orderStatus.status} -- '
                      f'this position has no resting target order; check_exit_one will poll for it instead.')
            return trade
    log.info(f'{symbol}: take-profit GTD limit SELL {qty}x @ {target_price:.2f} placed '
             f'(expires {order.goodTillDate}, status={trade.orderStatus.status}) -- resting on the books.')
    return trade


def _check_real_fill(ib, conid):
    """Sum today's BOT executions for this exact contract tagged with our own ORDER_REF --
    the only reliable way to tell a genuinely-cancelled entry order from one whose local
    status lied (see the Error 10349 note at this function's call site)."""
    matching = [f for f in ib.reqExecutions()
                if f.contract.conId == conid and f.execution.orderRef == ORDER_REF and f.execution.side == 'BOT']
    if not matching:
        return None
    total_qty = sum(f.execution.shares for f in matching)
    avg_price = sum(f.execution.price * f.execution.shares for f in matching) / total_qty
    return total_qty, avg_price


def _fresh_quote(ib, symbol, pos):
    """One-off quote, used only as an exit-price estimate in the rare
    broker-verified-but-unconfirmed-price fallback paths below -- NOT used
    for the target check anymore (that's the resting GTD order's job)."""
    if USE_OWL_DATA:
        today = now_ny().strftime('%Y%m%d')
        trading_class = 'SPXW' if symbol == 'SPX' else symbol
        occ = occ_symbol(symbol, trading_class, today, pos['strike'], pos['right'])
        return owl_quote(occ)
    return ib_quote(ib, symbol, 'SPXW' if symbol == 'SPX' else symbol, now_ny().strftime('%Y%m%d'),
                     pos['strike'], pos['right'])


def check_exit_one(ib, symbol, state: DayState, pos):
    """Evaluate and, if warranted, flatten ONE position. Returns True if this
    position is now closed (filled and recorded) and should be dropped from
    state.positions, False if it's still open (nothing to do yet, or a
    flatten order was submitted but hasn't filled -- retried next poll).

    The +20% target is no longer checked by polling a quote here -- it's a
    resting GTD limit SELL placed by try_enter right after entry (see
    place_take_profit), which fills on its own in real time regardless of
    whether this bot is even running. This function's job is just to (a)
    notice when that order has filled, so the trade gets recorded, and
    (b) handle the 15:30 EOD fallback for whatever hasn't filled by then --
    a clock-time condition IBKR has no single static order type for."""
    if pos.get('dry_run'):
        # Dry-run diagnostic path (live-account connection): no IBKR contract
        # was built, so there's nothing to re-quote via IBKR; OWL isn't used
        # here either since USE_OWL_DATA is False on the live account.
        return False

    tp_trade = pos.get('tp_trade')

    # Always poll a fresh quote against target here, regardless of what the resting GTD
    # order's local status claims -- don't trust that status as the only signal. Confirmed
    # live 2026-12-10: a malformed goodTillDate got the order rejected (Error 343) and
    # cancelled in the same second it was submitted; this function used to only check for
    # a dead order's status before falling back to active polling, which is exactly the
    # kind of trust in local order state that's bitten this codebase before (see the
    # Error-10349/10147 false-cancel notes elsewhere in this file and in ic/trade_ic.py) --
    # the order can look "live" locally while already dead at the broker, or vice versa.
    # Polling unconditionally means a dead/lying TP order is never the only thing standing
    # between a position and its target.
    if tp_trade is None or tp_trade.orderStatus.status != 'Filled':
        q = _fresh_quote(ib, symbol, pos)
        bid = q.get('bid') if q else None
        target_price = pos.get('entry_price', 0) * TARGET_MULT
        if bid is not None and bid >= target_price:
            # If the resting TP order is confirmed still ACTIVE at the broker (not dead,
            # not filled), don't race it with a second SELL -- it's already working this
            # exact target and will catch the fill on its own; firing a fallback order on
            # top of a live one risks the double-sell/naked-short failure mode documented
            # at this function's EOD flatten branch below (confirmed live 2026-11-10).
            # Only fall through to the fallback flatten when the TP order is NOT actively
            # resting (None, or a terminal non-filled status) -- the only time it's
            # actually this function's job to act instead of the resting order's.
            #
            # 'PendingSubmit' deliberately excluded from the trusted set: confirmed live
            # 2026-12-11 that Error 110 (bad tick) rejected a TP order instantly but it
            # stayed at 'PendingSubmit' forever rather than transitioning to 'Cancelled' --
            # place_take_profit's own creation-time check now catches that specific case,
            # but trusting bare PendingSubmit here too would silently reopen the same hole
            # for any later failure that gets stuck the same way. PreSubmitted/Submitted are
            # post-acceptance states a healthy order reaches within ~1s (see the entry
            # order's own fill log) -- only those count as real proof of life.
            if tp_trade is not None and tp_trade.orderStatus.status in ('PreSubmitted', 'Submitted', 'ApiPending'):
                pass  # TP order is live and working the target itself -- do nothing this poll.
            else:
                # Broker-verify the position is still actually open before selling -- the
                # resting TP order may have just filled concurrently with this poll (or
                # between polls), and submitting a second SELL on top of that would flip a
                # long position into a naked short.
                real_qty = _real_position_qty(ib, pos['contract'].conId)
                if real_qty is not None and real_qty <= 0:
                    add_note(state, f'{symbol}: target reached but broker already shows flat -- '
                                     f'resting TP order must have just filled; will pick that up next poll.')
                else:
                    log.warning(f'{symbol}: bid {bid:.2f} has reached target {target_price:.2f} -- flattening at '
                                f'market now (resting TP order status={tp_trade.orderStatus.status if tp_trade else None}).')
                    order = MarketOrder('SELL', pos['qty'])
                    order.tif = 'DAY'
                    order.orderRef = ORDER_REF
                    trade = ib.placeOrder(pos['contract'], order)
                    avg_price = wait_fill(ib, trade)
                    if avg_price is not None:
                        pnl_dollar = (avg_price - pos['entry_price']) * 100 * pos['qty']
                        pnl_pct = (avg_price - pos['entry_price']) / pos['entry_price'] * 100
                        log.info(f'{symbol}: target-reached fallback flatten FILLED {pos["qty"]}x @ {avg_price:.2f} '
                                 f'pnl=${pnl_dollar:+.0f} ({pnl_pct:+.1f}%)')
                        add_note(state, f'Target-reached fallback exit @ {avg_price:.2f}, pnl=${pnl_dollar:+.0f}')
                        if tp_trade is not None:
                            try:
                                ib.cancelOrder(tp_trade.order)
                            except Exception:
                                pass
                        append_live_trade({
                            'day': pos.get('day', now_ny().strftime('%Y-%m-%d')), 'symbol': symbol, 'right': pos['right'],
                            'strike': pos['strike'], 'entry_price': round(pos['entry_price'], 2),
                            'exit_price': round(avg_price, 2), 'contracts': pos['qty'], 'pnl_pct': round(pnl_pct, 1),
                            'pnl_dollar': round(pnl_dollar, 2), 'hit_target': True,
                            'entry_time': pos.get('entry_time', ''), 'exit_time': now_ny().strftime('%H:%M:%S'),
                        })
                        return True
                    # No confirmed fill -- fall through to the Filled-check and EOD-window
                    # handling below rather than leaving the position untouched this cycle.

    if tp_trade is not None and tp_trade.orderStatus.status == 'Filled':
        fill_price = tp_trade.orderStatus.avgFillPrice
        pnl_dollar = (fill_price - pos['entry_price']) * 100 * pos['qty']
        pnl_pct = (fill_price - pos['entry_price']) / pos['entry_price'] * 100
        log.info(f'{symbol}: TAKE-PROFIT FILLED {pos["qty"]}x {symbol} {pos["strike"]}{pos["right"]} @ {fill_price:.2f} '
                 f'(resting GTD limit order, filled on its own -- no polling needed) '
                 f'pnl=${pnl_dollar:+.0f} ({pnl_pct:+.1f}%)')
        add_note(state, f'Take-profit filled @ {fill_price:.2f}, pnl=${pnl_dollar:+.0f}')
        append_live_trade({
            'day': pos.get('day', now_ny().strftime('%Y-%m-%d')), 'symbol': symbol, 'right': pos['right'],
            'strike': pos['strike'], 'entry_price': round(pos['entry_price'], 2),
            'exit_price': round(fill_price, 2), 'contracts': pos['qty'], 'pnl_pct': round(pnl_pct, 1),
            'pnl_dollar': round(pnl_dollar, 2), 'hit_target': True,
            'entry_time': pos.get('entry_time', ''), 'exit_time': now_ny().strftime('%H:%M:%S'),
        })
        return True

    if now_ny().time() < EOD_FLATTEN_TIME:
        # Still before the hard cutoff and the resting order hasn't filled --
        # nothing for this bot to actively do, the order keeps working on its own.
        return False

    reason = '15:30 EOD flatten window (take-profit GTD did not fill in time)'
    hit_target = False

    # Cancel the resting TP before flattening at market -- it may also have already
    # auto-expired on IBKR's side (GTD past its goodTillDate); cancelOrder on an
    # already-inactive order is a harmless no-op either way.
    if tp_trade is not None:
        try:
            ib.cancelOrder(tp_trade.order)
        except Exception:
            pass
        ib.sleep(1)  # let the cancel register before checking the real broker position below

    q = _fresh_quote(ib, symbol, pos)

    # A previous flatten attempt for this exact contract may still be live or may have already
    # filled for real despite a local 'Cancelled' report -- don't blindly submit another SELL
    # on top of it. Confirmed live on 2026-11-10: this exact gap let a duplicate SELL flip a
    # long SPX position (+3x 7540C, +1x 7535C) into a naked short (-3x/-1x), which IBKR's margin
    # engine only caught on a THIRD attempt to sell even more. Check the real broker position
    # before submitting.
    real_qty = _real_position_qty(ib, pos['contract'].conId)
    if real_qty is not None and real_qty <= 0:
        # q['bid'] can itself be None (no usable quote right now) even though the
        # broker confirms the position is flat -- fall back to entry_price rather
        # than crash on a None subtraction; this only affects the logged/estimated
        # pnl figure, not anything already executed at the broker.
        exit_price = q['bid'] if q['bid'] is not None else pos['entry_price']
        pnl_dollar = (exit_price - pos['entry_price']) * 100 * pos['qty']
        pnl_pct = (exit_price - pos['entry_price']) / pos['entry_price'] * 100
        log.warning(f'{symbol}: broker position for {pos["strike"]}{pos["right"]} is already flat or short '
                    f'(qty={real_qty}) before submitting a new flatten order -- NOT selling more; treating as '
                    f'closed @ {exit_price:.2f} (estimated from last quote, no confirmed fill price).')
        add_note(state, f'Exit filled (broker-verified, pre-existing) @ {exit_price:.2f}, pnl=${pnl_dollar:+.0f}')
        append_live_trade({
            'day': pos.get('day', now_ny().strftime('%Y-%m-%d')), 'symbol': symbol, 'right': pos['right'],
            'strike': pos['strike'], 'entry_price': round(pos['entry_price'], 2),
            'exit_price': round(exit_price, 2), 'contracts': pos['qty'], 'pnl_pct': round(pnl_pct, 1),
            'pnl_dollar': round(pnl_dollar, 2), 'hit_target': hit_target,
            'entry_time': pos.get('entry_time', ''), 'exit_time': now_ny().strftime('%H:%M:%S'),
        })
        return True

    # The resting TP can have PARTIALLY filled before expiring/being cancelled here (the
    # market traded through part of the limit order's size but not all of it before EOD) --
    # flattening the original full pos['qty'] in that case would oversell and flip the
    # remainder into a naked short. Sell only what's actually still held.
    already_filled_qty = 0.0
    tp_fill_price = None
    remaining_qty = pos['qty']
    if real_qty is not None and real_qty > 0:
        remaining_qty = real_qty
        if real_qty < pos['qty']:
            already_filled_qty = pos['qty'] - real_qty
            tp_fill_price = tp_trade.orderStatus.avgFillPrice if tp_trade is not None else None
            log.warning(f'{symbol}: take-profit PARTIALLY filled before EOD -- {already_filled_qty:.0f}x already '
                        f'sold via TP{f" @ {tp_fill_price:.2f}" if tp_fill_price else ""}, flattening the '
                        f'remaining {remaining_qty:.0f}x at market instead of the original {pos["qty"]}x.')

    order = MarketOrder('SELL', remaining_qty)
    order.tif = 'DAY'   # see entry order above -- same Error-10349 exposure on an unset TIF
    order.orderRef = ORDER_REF
    trade = ib.placeOrder(pos['contract'], order)
    log.info(f'{symbol}: FLATTEN {remaining_qty:.0f}x {pos["strike"]}{pos["right"]} ({reason}) order submitted, waiting for fill...')
    fill_price = wait_fill(ib, trade)
    if fill_price is None:
        # Same false-'Cancelled' artifact as the entry side (Error 10349) -- verify against the
        # real broker position before conceding and retrying next poll.
        ib.sleep(2)
        real_qty_after = _real_position_qty(ib, pos['contract'].conId)
        if real_qty_after is not None and real_qty_after <= 0:
            exit_price = q['bid'] if q['bid'] is not None else pos['entry_price']
            pnl_dollar = (exit_price - pos['entry_price']) * 100 * remaining_qty
            if already_filled_qty and tp_fill_price is not None:
                pnl_dollar += (tp_fill_price - pos['entry_price']) * 100 * already_filled_qty
            pnl_pct = (exit_price - pos['entry_price']) / pos['entry_price'] * 100
            log.warning(f'{symbol}: flatten order status unclear (local={trade.orderStatus.status}) but broker '
                        f'position is now flat/short (qty={real_qty_after}) -- using that, NOT submitting a '
                        f'duplicate SELL. Treating as closed @ {exit_price:.2f} (estimated).')
            add_note(state, f'Exit filled (broker-verified) @ {exit_price:.2f}, pnl=${pnl_dollar:+.0f}')
            append_live_trade({
                'day': pos.get('day', now_ny().strftime('%Y-%m-%d')), 'symbol': symbol, 'right': pos['right'],
                'strike': pos['strike'], 'entry_price': round(pos['entry_price'], 2),
                'exit_price': round(exit_price, 2), 'contracts': pos['qty'], 'pnl_pct': round(pnl_pct, 1),
                'pnl_dollar': round(pnl_dollar, 2), 'hit_target': hit_target,
                'entry_time': pos.get('entry_time', ''), 'exit_time': now_ny().strftime('%H:%M:%S'),
            })
            return True
        log.error(f'{symbol}: flatten order for {pos["strike"]}{pos["right"]} did not fill within '
                   f'{FILL_TIMEOUT_SECS}s (status={trade.orderStatus.status}); will keep retrying next poll.')
        return False

    # Blend in the already-filled TP leg's pnl, if there was a partial fill (see above).
    pnl_dollar = (fill_price - pos['entry_price']) * 100 * remaining_qty
    if already_filled_qty and tp_fill_price is not None:
        pnl_dollar += (tp_fill_price - pos['entry_price']) * 100 * already_filled_qty
    pnl_pct = pnl_dollar / (pos['entry_price'] * 100 * pos['qty']) * 100
    log.info(f'{symbol}: EXIT FILLED {pos["qty"]}x {symbol} {pos["strike"]}{pos["right"]} '
             f'({f"{already_filled_qty:.0f}x TP @ {tp_fill_price:.2f} + " if already_filled_qty else ""}'
             f'{remaining_qty:.0f}x flatten @ {fill_price:.2f}) '
             f'({reason}) pnl=${pnl_dollar:+.0f} ({pnl_pct:+.1f}%)')
    add_note(state, f'Exit filled @ {fill_price:.2f}, pnl=${pnl_dollar:+.0f}')

    # Blended effective exit price across both legs, for the ledger's single exit_price column.
    effective_exit_price = ((tp_fill_price * already_filled_qty + fill_price * remaining_qty) / pos['qty']
                             if already_filled_qty and tp_fill_price is not None else fill_price)

    append_live_trade({
        'day': pos.get('day', now_ny().strftime('%Y-%m-%d')),
        'symbol': symbol,
        'right': pos['right'],
        'strike': pos['strike'],
        'entry_price': round(pos['entry_price'], 2),
        'exit_price': round(effective_exit_price, 2),
        'contracts': pos['qty'],
        'pnl_pct': round(pnl_pct, 1),
        'pnl_dollar': round(pnl_dollar, 2),
        'hit_target': hit_target,
        'entry_time': pos.get('entry_time', ''),
        'exit_time': now_ny().strftime('%H:%M:%S'),
    })
    return True


def _real_position_qty(ib, conid):
    """Real broker position for this exact contract, or 0.0 if it isn't held at all. Used to
    verify the true state before submitting a flatten SELL, since local order status can lie
    (see the Error 10349 note at this function's call sites)."""
    try:
        for p in ib.positions():
            if p.contract.conId == conid:
                return p.position
        return 0.0
    except Exception as e:
        log.error(f'_real_position_qty: failed to fetch positions ({e}).')
        return None


def _find_resting_tp(ib, conid):
    """An active (not filled/cancelled) SELL LIMIT order on this exact contract,
    tagged with our own ORDER_REF -- used by reconcile_existing_positions to
    re-attach a take-profit order placed by a prior instance of this same bot
    (same clientId) instead of blindly placing a second one on top of it."""
    try:
        open_trades = ib.reqAllOpenOrders()
    except Exception as e:
        log.warning(f'_find_resting_tp: reqAllOpenOrders failed ({e}); will place a fresh TP instead.')
        return None
    for t in open_trades:
        if (t.contract.conId == conid and t.order.action == 'SELL' and t.order.orderRef == ORDER_REF
                and t.orderStatus.status not in ('Filled', 'Cancelled', 'ApiCancelled', 'Inactive')):
            return t
    return None


def check_exit(ib, symbol, state: DayState):
    if not state.entered or state.closed or not state.positions:
        return
    # Iterate a snapshot of the list since check_exit_one may submit an order
    # and block (via wait_fill) -- don't mutate state.positions while that's
    # in flight. One closed position per poll cycle is managed here; any
    # others still open just get picked up again on the next poll.
    for pos in list(state.positions):
        if check_exit_one(ib, symbol, state, pos):
            state.positions.remove(pos)
            break
    if not state.positions:
        state.closed = True


def reconcile_existing_positions(ib, states, today_str):
    """On (re)connect, fold any option position already open in the account
    for today's expiry into DayState if this process has no record of it --
    e.g. left over from a prior instance that filled an entry and then got
    restarted before exiting. Without this, a restart silently orphans a
    real fill: DayState always starts fresh, so no exit logic (target/EOD
    flatten) would ever manage it again for the rest of the day.

    SCOPED STRICTLY to mom10's own fills via ORDER_REF (2026-11-06): this
    account runs other strategies (trade_fade, trade_ic, credit_spread/
    paper_trade) against the same SPX/QQQ 0DTE universe. A long option
    position here is NOT necessarily mom10's -- e.g. a credit spread's long
    (protective) leg is also a positive/long position in the same symbols.
    Only a position with at least one BOT execution tagged orderRef=ORDER_REF
    is ever reconciled; everything else is left alone for its own strategy's
    bot to manage."""
    today_compact = today_str.replace('-', '')
    try:
        positions = ib.positions()
    except Exception as e:
        log.error(f'reconcile: failed to fetch positions ({e}); skipping reconciliation this connection.')
        return

    fills_by_conid = {}
    try:
        for f in ib.reqExecutions():
            if f.execution.side == 'BOT' and f.execution.orderRef == ORDER_REF:
                fills_by_conid.setdefault(f.contract.conId, []).append(f)
    except Exception as e:
        log.error(f'reconcile: could not fetch executions ({e}); skipping reconciliation this connection '
                  f'(refusing to guess which open positions are ours without them).')
        return

    for p in positions:
        c = p.contract
        if c.secType != 'OPT' or c.symbol not in states:
            continue
        if c.lastTradeDateOrContractMonth != today_compact:
            continue
        if p.position <= 0:
            continue  # this strategy only ever holds long option positions

        matching = fills_by_conid.get(c.conId, [])
        if not matching:
            continue  # not opened by mom10 (no orderRef=ORDER_REF execution) -- not ours, leave it alone

        sym = c.symbol
        st = states[sym]
        # Collect EVERY matching position, not just the first -- a symbol can
        # have more than one open (e.g. several restarts each re-entering
        # before this strict entry window existed). Dedupe by conId in case
        # reconcile ever runs twice for the same still-open position.
        if any(existing.get('contract') and existing['contract'].conId == c.conId for existing in st.positions):
            continue

        total_qty = sum(f.execution.shares for f in matching)
        entry_price = sum(f.execution.price * f.execution.shares for f in matching) / total_qty

        qty = int(p.position)
        right = c.right
        strike = c.strike

        # A reconciled position needs its own resting take-profit GTD limit order --
        # without one, check_exit_one has nothing to check until the 15:30 fallback,
        # leaving it completely unmanaged for however long remains of the morning/
        # afternoon. Look for one this process (or a prior instance, same clientId)
        # already has resting on the books before placing a fresh one, so a restart
        # never ends up with two TP orders live for the same position.
        tp_trade = _find_resting_tp(ib, c.conId)
        if tp_trade is not None:
            log.info(f'{sym}: found an already-resting take-profit GTD order for {strike}{right} '
                     f'(orderId={tp_trade.order.orderId}) -- re-attaching instead of placing a new one.')
        else:
            tp_trade = place_take_profit(ib, sym, c, qty, entry_price * TARGET_MULT, today_str)
            log.info(f'{sym}: no resting take-profit found for the reconciled {strike}{right} position -- placed a fresh one.')

        st.entered = True
        st.right = right
        st.signal_resolved = True
        st.positions.append({
            'contract': c, 'qty': qty, 'entry_price': round(entry_price, 2), 'right': right,
            'strike': strike, 'entry_time': 'reconciled', 'day': today_str, 'tp_trade': tp_trade,
        })
        msg = (f'{sym}: RECONCILED existing position from a prior instance -- '
               f'{qty}x {strike}{right} @ {entry_price:.2f} (now under normal exit management)')
        log.info(msg)
        add_note(st, msg)

    for sym, st in states.items():
        n = len(st.positions)
        if n > 1:
            log.warning(f'{sym}: {n} separate open positions reconciled for today ({today_str}) -- '
                        f'all will be exited independently (target or 15:30 flatten), not just one.')


def serialize_state(sym, st: DayState):
    positions = [
        {
            'strike': p.get('strike'),
            'right': p.get('right'),
            'qty': p.get('qty'),
            'entry_price': p.get('entry_price'),
            'theoretical_dollar_target': (p.get('entry_price') or 0) * 0.20 * 100 * (p.get('qty') or 0),
            'tp_order_status': p['tp_trade'].orderStatus.status if p.get('tp_trade') is not None else None,
        }
        for p in st.positions
    ]
    return {
        'symbol': sym,
        'atr_val': st.atr_val,
        'atr_ready': st.atr_ready,
        'last_underlying': st.last_underlying,
        'signal_resolved': st.signal_resolved,
        'right': st.right,
        'entered': st.entered,
        'entry_window_missed': st.entry_window_missed,
        'closed': st.closed,
        'positions': positions,
        'last_quote_note': st.last_quote_note,
        'notes': st.notes,
    }


def write_status(connected, account, states, extra_note=None):
    payload = {
        'updated_at': now_ny().strftime('%Y-%m-%d %H:%M:%S ET'),
        'connected': connected,
        'dry_run': DRY_RUN,
        'use_owl_data': USE_OWL_DATA,
        'account': account,
        'note': extra_note,
        'symbols': {sym: serialize_state(sym, st) for sym, st in states.items()},
    }
    tmp = STATUS_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(STATUS_FILE)


def main():
    global USE_OWL_DATA
    log.info(f'Starting trade_mom10 bot. TRADING_MODE={TRADING_MODE} PORT={PORT} DRY_RUN={DRY_RUN} SCALE_MULT={SCALE_MULT}')
    states = {sym: DayState() for sym in SYMBOLS}
    current_trading_day = None
    reconciled_today = False
    write_status(False, None, states, extra_note='Connecting to TWS...')

    ib = None
    account = None
    underlyings = None

    try:
        while True:
            try:
                t = now_ny()

                # --- (re)connect, including after an overnight TWS restart or any dropped session ---
                if ib is None or not ib.isConnected():
                    try:
                        ib, is_paper = connect()
                        # USE_OWL_DATA is set inside connect() itself now (paper -> always OWL;
                        # live -> IBKR preferred, OWL fallback only if the live data probe failed) --
                        # don't overwrite that decision here.
                        log.info(f'Data source: {"OWL" if USE_OWL_DATA else "IBKR"} '
                                 f'(TRADING_MODE={TRADING_MODE})')
                        account = ib.managedAccounts()[0] if ib.managedAccounts() else None
                        underlyings = {sym: underlying_contract(ib, sym) for sym in SYMBOLS}
                        write_status(True, account, states, extra_note='Connected.')
                    except Exception as e:
                        log.error(f'Connection failed: {e}; retrying in {RECONNECT_WAIT_SECS}s.')
                        write_status(False, None, states, extra_note=f'Connection failed: {e}; retrying...')
                        pytime.sleep(RECONNECT_WAIT_SECS)
                        continue

                # --- new trading day: reset per-symbol state so yesterday's signal doesn't carry over ---
                if current_trading_day != t.date():
                    if current_trading_day is not None:
                        log.info(f'New trading day ({t.date()}); resetting state for {", ".join(SYMBOLS)}.')
                    states = {sym: DayState() for sym in SYMBOLS}
                    current_trading_day = t.date()
                    reconciled_today = False

                # --- pick up any position already open in the account that this
                # process (a fresh restart) has no in-memory record of yet ---
                if not reconciled_today:
                    reconcile_existing_positions(ib, states, t.strftime('%Y-%m-%d'))
                    reconciled_today = True
                    write_status(True, account, states, extra_note='Connected.')

                is_market_hours = t.weekday() < 5 and t.time() <= MARKET_CLOSE
                if not is_market_hours:
                    write_status(True, account, states,
                                 extra_note=f'Outside regular trading hours ({t.strftime("%Y-%m-%d %H:%M")} ET) '
                                            f'-- idling, checking every {IDLE_POLL_SECS}s.')
                    ib.sleep(IDLE_POLL_SECS)
                    continue

                today_str = t.strftime('%Y-%m-%d')
                for sym in SYMBOLS:
                    st = states[sym]
                    if st.closed or st.entry_window_missed or (st.signal_resolved and st.right is None):
                        continue
                    try:
                        bars = owl_bars(sym, today_str) if USE_OWL_DATA else ib_bars(ib, underlyings, sym)
                        update_signal(st, bars)
                        try_enter(ib, sym, st)
                        check_exit(ib, sym, st)
                        write_status(True, account, states)
                    except Exception as e:
                        # Used to be only partially caught (just the bars fetch) -- an error
                        # anywhere in try_enter/check_exit/write_status would crash the whole
                        # process silently under nohup. Log it and move on instead.
                        log.error(f'{sym}: unhandled error in poll loop ({type(e).__name__}: {e}); continuing.')

                # Poll tightly right as the 10:04:00-10:05:00 entry window opens
                # so entry isn't delayed up to 15s into it waiting on the normal
                # poll cadence (the window itself is wide enough now that the
                # normal cadence can't skip over it entirely, unlike the old 10s
                # version).
                t_now = now_ny().time()
                sleep_secs = TIGHT_POLL_SECS if TIGHT_POLL_START <= t_now <= TIGHT_POLL_END else POLL_SECS
                ib.sleep(sleep_secs)
            except Exception as e:
                # Outer safety net: anything not already caught above.
                log.error(f'Unhandled error in main loop ({type(e).__name__}: {e}); continuing after {RECONNECT_WAIT_SECS}s.')
                pytime.sleep(RECONNECT_WAIT_SECS)
    except KeyboardInterrupt:
        log.info('Interrupted by user.')
        write_status(True, account, states, extra_note='Stopped by user.')
    finally:
        if ib is not None and ib.isConnected():
            ib.disconnect()
        log.info('Disconnected.')
        log.info('Disconnected.')


if __name__ == '__main__':
    main()
