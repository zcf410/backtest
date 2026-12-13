"""
IB PAPER TRADING -- places real orders against Interactive Brokers' paper
account (simulated money, real paper-account matching engine). Signal
generation (IVP/VRP/HV30) and strike targeting still come from OWL, exactly
as in backtest.py -- IB is used only as the execution venue: qualifying real
contracts, submitting the combo order to open, then (once that fill is
confirmed, see FILL TRACKING below) a GTC limit order for the 50% profit
target, and a market/limit order to force-close at 21 DTE.

Run this with the ib_async-equipped interpreter, e.g.:
  ~/proj/0dte/.venv/bin/python3 trade_ivp_BS.py          # runs forever
  ~/proj/0dte/.venv/bin/python3 trade_ivp_BS.py --once   # single pass, exits (for manual checks)

STAYS UP, ACTS ON THE CLOCK
----------------------------
With no --once flag this runs forever: every POLL_SECONDS_OPEN during the
NYSE regular session (9:30-16:00 America/New_York, Mon-Fri -- no holiday
calendar, see below) it runs one pass over all symbols (open/manage/close as
appropriate); outside that window it just checks the clock every
POLL_SECONDS_CLOSED and does nothing (no OWL calls, no IB connection held).
New entries stop being attempted inside the last ENTRY_CUTOFF_MINUTES before
the close, since a same-day DAY order has no realistic time left to fill.
Each pass is independently try/excepted so one bad symbol or a dropped OWL/IB
call doesn't take the whole process down -- it just logs and retries next
poll. The IB connection is held open across the session and only
reconnected if it drops or markets just opened.
Known gap: NYSE holidays aren't modeled -- on a holiday this will see
"weekday + in session hours" and try to act; OWL simply won't have fresh
data for most of it and the existing empty/stale-data guards make it a
no-op in practice, but it's not a real holiday calendar.

SAFETY
------
- TRADING_MODE (env var, 'paper' default or 'live') picks the port -- 7497 (TWS paper) or
  7496 (TWS live) -- and connect_ib() checks the actual connected account against it in
  BOTH directions: paper mode refuses anything but a "DU"/"DF"-prefixed account, live mode
  refuses a "DU"/"DF"-prefixed account. This is checked every run, not just once -- a
  reconnect to the wrong terminal instance will still be caught.
- DRY_RUN is a separate, independent gate on top of TRADING_MODE -- TRADING_MODE=live alone
  never places an order; DRY_RUN=False is still required too. Both together place real live
  orders. DRY_RUN below is False per your instruction (places real paper orders in the
  default TRADING_MODE=paper). Flip it
  back to True to fall back to pure bookkeeping (no IB orders) if you ever want to test
  logic changes without touching the account.
- BULLPUT_SYMBOLS (env var, comma-separated, default "SPX,QQQ") picks which symbols this bot
  actually trades out of SYMBOLS_ALL (SPY/QQQ/SPX) -- e.g. BULLPUT_SYMBOLS=SPX,QQQ,SPY to add
  SPY back. An unknown symbol in the list refuses to start, same as a bad TRADING_MODE. If a
  symbol is excluded while it's still holding an open position in paper_state.json, load_state()
  warns loudly at startup -- that position gets NO further management (no profit-target/
  time-stop checks at all) until the symbol is added back in or the position is closed by hand.

CONCURRENT POSITIONS
---------------------
STATE[sym] is a LIST of open positions, not a single slot -- BULLPUT_MAX_CONCURRENT (env var,
default 3) caps how many can be open per symbol at once. This mirrors backtest_multi.py's
finding that a 2-3 concurrent-position cap is the realistic sweet spot across all three
symbols (better total $ than one-at-a-time, without the margin blowup of unlimited stacking).
Each new position is still sized independently off the same 5%-of-$100k risk cap / Kelly
formula -- it does NOT shrink to account for what else is already open for that symbol, so
margin at risk scales up roughly linearly with however many positions are open (same caveat
backtest_multi.py's report section calls out). At most ONE new position is opened per symbol
per calendar day regardless of remaining capacity -- the entry signal is computed off a daily
bar that doesn't change between polls within the same day, so without this guard a symbol
with open capacity would just keep opening identical-day duplicates every POLL_SECONDS_OPEN.

COMBO ORDER CONVENTION (BAG contract)
--------------------------------------
Per IB's own combo-order convention, the parent order action is always "BUY"
-- the individual ComboLegs carry the real buy/sell direction, and lmtPrice
is the net price for "buying" that exact combination of leg actions:
  OPEN:  leg1 SELL short put, leg2 BUY long put  -> lmtPrice = -entry_credit
         (a negative price on a "BUY" order means you're paid, i.e. a credit)
  CLOSE: leg1 BUY back the short put, leg2 SELL the long put
         -> lmtPrice = +target_debit (positive = what you pay to close)

FILL TRACKING (why the open and close orders aren't submitted together)
-------------------------------------------------------------------------
IB rejects a resting order on the opposite side of a contract you don't yet
hold (reg: can't be on both sides of the market at once) -- confirmed live
on 2026-11-06, Error 201, when this script tried to submit the GTC
profit-target close order in the same run as the still-unfilled open order.
So entry and the protective close order are now two separate steps:
  1. try_open_position submits ONLY the opening combo order and records
     ib_close_order_id=None ("pending_fill").
  2. manage_open_position, on a position with ib_close_order_id=None, checks
     IB's actual option positions: if the legs are now held, it submits the
     GTC profit-target order at that point (now legal, since the position
     exists); if the open order is no longer resting and no position showed
     up, it was cancelled/expired unfilled and the slot is cleared for a
     fresh entry attempt; otherwise it's still resting and the run leaves it
     alone.
"""
import asyncio
import datetime as dt
import json
import logging
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from ib_async import IB, Option, ComboLeg, Contract, Order

from owl_client import get_bars
from bs import strike_for_put_delta
from backtest import (
    bars_to_df, build_daily_signals, deep_history, ivp_tier, next_friday_near_dte,
    occ_symbol,
    ACCOUNT, RISK_CAP_PCT, KELLY_BASE_PCT, TARGET_DELTA, WIDTH_PCT_OF_SPOT,
    TARGET_DTE, TIME_STOP_DTE, PROFIT_TARGET_PCT, MULT,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config


async def resolve_strike_contract_live(ib, root, expiry, right, target_strike, anchor_date, lookback_days=10, exclude=None):
    """Live counterpart to backtest.py's resolve_strike_contract -- NOT a drop-in reuse of it,
    on purpose, because that function's date window is backwards for live use.

    backtest.resolve_strike_contract queries get_bars(from_=anchor_date, to_=anchor_date+4days).
    In backtesting anchor_date is always a past historical date, so that window is still safely
    in the past relative to whenever the backtest script actually runs -- it checks "did this
    contract trade in the few days after entry". Live, anchor_date is today, so that same
    window asks OWL for bars dated in the FUTURE, which can never exist -- confirmed live
    2026-11-21: this was silently returning zero results for every single call, root cause of
    the "couldn't resolve a short-put/long-put strike in OWL" message that's been showing up
    for SPY/SPX for weeks. Fixed here by looking BACKWARD (anchor_date-lookback_days to
    anchor_date+1) for a recent trade print instead.

    Separately, far-dated (30-45+ DTE) SPX/SPY chains are often only listed at coarse strike
    increments ($50 for SPXW, confirmed live) rather than every $1 like a 0DTE chain -- walking
    by a fixed $1 step (as the backtest version does, fine for 0DTE) can miss the real listed
    strikes entirely. This tries increasingly coarse increments (1/5/10/25/50), each time
    rounding the target to that increment's own grid before walking outward from it (walking
    from the raw, unaligned target at a coarse step can overshoot every real strike -- the
    rounding step matters, not just the increment size).

    exclude: strikes to skip even if they have data -- for far-dated/deep-OTM SPX legs the
    walk above can find no real listed strike between the short and long targets and
    converge back onto the SHORT leg's own strike, producing a degenerate zero-width
    spread (confirmed live 2026-11-23/24: entry_credit computed as exactly $0.00 because
    short_sym == long_sym). Pass the short strike here when resolving the long leg so it's
    forced to keep walking outward instead of silently reusing it.

    Each OWL candidate is also checked against IBKR's own contract database (qualify_ib_option)
    before being accepted -- OWL having a historical print for a strike does NOT mean IBKR
    currently lists it (confirmed live 2026-11-24: OWL had data for SPXW 6550 @ 2027-01-08,
    but IBKR's reqContractDetails rejected it with Error 200 'No security definition has
    been found', which previously only surfaced downstream as a failed order placement
    instead of here where it can still fall back to the next candidate strike)."""
    from_s = str(anchor_date - dt.timedelta(days=lookback_days))
    to_s = str(anchor_date + dt.timedelta(days=1))
    tried = set(exclude) if exclude else set()
    for inc in (1, 5, 10, 25, 50):
        aligned_base = round(target_strike / inc) * inc
        for mult in range(0, 7):
            candidates = {aligned_base} if mult == 0 else {aligned_base - mult * inc, aligned_base + mult * inc}
            for k in candidates:
                if k <= 0 or k in tried:
                    continue
                tried.add(k)
                sym = occ_symbol(root, expiry, right, k)
                d = get_bars(sym, period="1d", from_=from_s, to=to_s)
                if not d["bars"]:
                    continue
                if await qualify_ib_option(ib, root, expiry, k, right) is None:
                    continue
                return sym, k, bars_to_df(d["bars"])
    return None, None, None

HERE = Path(__file__).parent
STATE_FILE = HERE / "paper_state.json"
LEDGER_FILE = HERE / "paper_trades.csv"
LOG_FILE = HERE / "trade_ivp_BS.log"

# TRADING_MODE is the one switch for going live: edit config.py at the repo root
# (shared by all 4 bots) and restart. It picks
# the TWS port (7497 paper / 7496 live) and is checked against the actual connected account
# in BOTH directions in connect_ib() -- paper mode refuses anything but a paper-prefixed
# account, live mode refuses a paper-prefixed account. DRY_RUN stays separate and independent:
# TRADING_MODE=live alone never places an order, DRY_RUN=False is still required on top of it.
#
# NOTE on data sourcing: this bot gets both underlying AND option historical bars through one
# shared OWL call (get_bars, imported above) -- there's no existing IBKR-native equivalent to
# fall back to here (unlike live/trade_fade.py and live/trade_mom10.py, which already have both
# paths built). TRADING_MODE=live does not change data sourcing for that reason; it only changes
# the account/port and the order-placement safety checks. Revisit if OWL coverage becomes the
# weaker link for a live account.
TRADING_MODE = config.TRADING_MODE.strip().lower()
if TRADING_MODE not in ('paper', 'live'):
    raise SystemExit(f"TRADING_MODE must be 'paper' or 'live', got {TRADING_MODE!r}")

IB_HOST = "127.0.0.1"
IB_PORT = 7496 if TRADING_MODE == 'live' else 7497   # 7497 = TWS paper port, 7496 = TWS live port.
IB_CLIENT_ID = 91
ORDER_REF = 'bullput'       # tags every order this bot places -- see live/trade_mom10.py's ORDER_REF for why:
                            # same account runs multiple strategies on overlapping underlyings, so anything
                            # doing its own position reconciliation needs orderRef to tell whose fill is whose.
# Per-strategy sizing multiplier -- set BULLPUT_SCALE in config.py (repo root) to scale this
# strategy's position size up or down relative to its normal risk-cap/Kelly sizing without touching
# code. 1.0 = unchanged, 0.5 = half size (still floors to 1 if > 0), 0 = scaled off entirely.
# See config.py for how this is set across all 4 bots at once.
SCALE_MULT = float(getattr(config, 'BULLPUT_SCALE', 1.0))
PAPER_ACCOUNT_PREFIXES = ("DU", "DF")  # IB's paper-account ID prefixes

# DRY_RUN is independently configurable, same as TRADING_MODE -- edit config.py and restart.
DRY_RUN = bool(config.DRY_RUN)

ET = ZoneInfo("America/New_York")
MARKET_OPEN = dt.time(9, 30)
MARKET_CLOSE = dt.time(16, 0)
POLL_SECONDS_OPEN = 120     # how often to run a full pass during market hours
POLL_SECONDS_CLOSED = 900   # how often to just check the clock otherwise
ENTRY_CUTOFF_MINUTES = 30   # stop opening new same-day DAY orders this close to the bell
IB_RECONNECT_BACKOFF = 60   # seconds to wait after a failed IB connect attempt

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(LOG_FILE)],
)
logging.getLogger("ib_async").setLevel(logging.WARNING)  # its own per-message chatter is too verbose to run unattended
log = logging.getLogger(__name__)


def market_status(now_et):
    if now_et.weekday() >= 5:
        return "weekend"
    if now_et.time() < MARKET_OPEN:
        return "pre-market"
    if now_et.time() >= MARKET_CLOSE:
        return "after-hours"
    return "open"


def minutes_to_close(now_et):
    close_dt = now_et.replace(hour=MARKET_CLOSE.hour, minute=MARKET_CLOSE.minute, second=0, microsecond=0)
    return (close_dt - now_et).total_seconds() / 60

SYMBOLS_ALL = {
    "SPY": {"und_sym": "SPY", "root": "SPY", "fixed_width": None},
    "QQQ": {"und_sym": "QQQ", "root": "QQQ", "fixed_width": None},
    "SPX": {"und_sym": "SPX", "root": "SPXW", "fixed_width": 20},
}
# Which symbols this bot actually trades -- set BULLPUT_SYMBOLS in config.py (repo root)
# as a comma-separated string to override. Defaults to SPX,QQQ. Each entry must be a key
# in SYMBOLS_ALL above; anything else is a config error and refuses to start, same as a
# bad TRADING_MODE.
_requested_syms = [s.strip().upper() for s in config.BULLPUT_SYMBOLS.split(',') if s.strip()]
_unknown_syms = [s for s in _requested_syms if s not in SYMBOLS_ALL]
if _unknown_syms:
    raise SystemExit(f"BULLPUT_SYMBOLS has unknown symbol(s) {_unknown_syms}, must be from {list(SYMBOLS_ALL)}")
if not _requested_syms:
    raise SystemExit("BULLPUT_SYMBOLS resolved to an empty symbol list")
SYMBOLS = {s: SYMBOLS_ALL[s] for s in _requested_syms}

# How many positions can be open per symbol at once -- see CONCURRENT POSITIONS in the
# module docstring. Must be a positive integer, same validation style as the other knobs.
MAX_CONCURRENT_POSITIONS = int(config.BULLPUT_MAX_CONCURRENT)
if MAX_CONCURRENT_POSITIONS < 1:
    raise SystemExit(f"BULLPUT_MAX_CONCURRENT must be >= 1, got {MAX_CONCURRENT_POSITIONS}")

LEDGER_COLS = [
    "symbol", "entry_date", "exit_date", "expiry", "ivp", "ivp_mult",
    "spot_entry", "vix_entry", "short_strike", "long_strike", "width",
    "entry_credit", "exit_credit", "contracts", "pnl_per_contract",
    "pnl_total", "exit_reason", "ib_open_order_id", "ib_close_order_id",
]


def load_state():
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text())
    else:
        state = {}
    # Migrate the pre-multi-position format (one slot per symbol: a single position dict,
    # or None) into a list -- paper_state.json was all-null across every symbol the last
    # time this ran single-position, so this is precautionary, not a path actually
    # exercised yet, but a real position dict sitting there on disk must not be dropped.
    for sym, val in list(state.items()):
        if val is None:
            state[sym] = []
        elif isinstance(val, dict):
            state[sym] = [val]
    for sym in SYMBOLS:
        state.setdefault(sym, [])
    # A symbol can carry open position(s) in the state file from a previous launch that
    # had it in BULLPUT_SYMBOLS, even if the current launch excludes it -- run_cycle only
    # ever iterates SYMBOLS, so an excluded symbol's open position(s) would otherwise just
    # sit there silently unmanaged (no profit-target/time-stop checks, nothing). Warn
    # loudly rather than let that happen quietly.
    orphaned = [sym for sym, positions in state.items() if positions and sym not in SYMBOLS]
    if orphaned:
        log.warning(f"*** {orphaned} have open position(s) in {STATE_FILE.name} but are NOT in the "
                    f"active BULLPUT_SYMBOLS={list(SYMBOLS)} -- they will NOT be managed (no exit checks "
                    f"at all) until added back. Add them back or close them manually. ***")
    return state


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))


def append_ledger(row):
    for c in LEDGER_COLS:
        row.setdefault(c, None)
    df = pd.DataFrame([row])[LEDGER_COLS]
    header = not LEDGER_FILE.exists()
    df.to_csv(LEDGER_FILE, mode="a", header=header, index=False)


async def connect_ib():
    ib = IB()
    await ib.connectAsync(IB_HOST, IB_PORT, clientId=IB_CLIENT_ID, timeout=10)
    accounts = ib.managedAccounts()
    is_paper = bool(accounts) and any(a.startswith(PAPER_ACCOUNT_PREFIXES) for a in accounts)

    # Bidirectional: TRADING_MODE declares intent, the actual connected account must match
    # it in EITHER direction, so a stale/misconfigured TRADING_MODE fails loudly instead of
    # silently running against the wrong book.
    if TRADING_MODE == 'paper' and not is_paper:
        ib.disconnect()
        raise RuntimeError(
            f"REFUSING TO TRADE: TRADING_MODE=paper but connected account(s) {accounts} don't "
            f"look like an IB paper account (expected a prefix in {PAPER_ACCOUNT_PREFIXES}). "
            f"This guard exists specifically so a port/config mistake can't touch a live account."
        )
    if TRADING_MODE == 'live' and is_paper:
        ib.disconnect()
        raise RuntimeError(
            f"REFUSING TO TRADE: TRADING_MODE=live but connected account(s) {accounts} look "
            f"like a paper account (prefix in {PAPER_ACCOUNT_PREFIXES}). Refusing to proceed -- "
            f"either TRADING_MODE or the TWS session you connected to is misconfigured."
        )
    if TRADING_MODE == 'live':
        log.warning("=" * 70)
        log.warning(f"  LIVE ACCOUNT CONNECTED: {accounts}  (TRADING_MODE=live)")
        log.warning(f"  DRY_RUN={DRY_RUN}  -- {'no orders will be placed' if DRY_RUN else 'REAL ORDERS WILL BE PLACED'}")
        log.warning("=" * 70)
    log.info(f"  IB connected ({'paper' if is_paper else 'LIVE'} account {accounts[0]}, port {IB_PORT})")
    if TRADING_MODE == 'live':
        # This account was subscribed to real-time OPRA (US Equity and Options Add-On
        # Streaming Bundle) on 2026-12-02 -- probe with a real, near-the-money SPX option
        # contract (not just the underlying index, which is a separate subscription) before
        # trusting it, same reasoning as live/trade_fade.py's probe. Must use the async-safe
        # IB calls here (qualifyContractsAsync, asyncio.sleep) -- this function is itself a
        # coroutine already running inside the event loop, so the sync wrapper methods
        # (qualifyContracts, ib.sleep) raise "event loop is already running" instead of working.
        ib.reqMarketDataType(1)
        try:
            spot = None
            try:
                bars = get_bars('SPX', period='1d', from_=dt.date.today().isoformat(),
                                 to=dt.date.today().isoformat())
                if bars:
                    spot = bars[-1].get('c') or bars[-1].get('close')
            except Exception:
                pass
            atm_strike = round((spot or 7400) / 5) * 5  # SPXW strikes step in 5s near the money

            expiry = dt.date.today()
            for _ in range(5):
                if expiry.weekday() < 5:
                    break
                expiry += dt.timedelta(days=1)
            probe = Option('SPX', expiry.strftime('%Y%m%d'), atm_strike, 'C', 'CBOE',
                            tradingClass='SPXW', currency='USD', multiplier='100')
            await ib.qualifyContractsAsync(probe)
            ticker = ib.reqMktData(probe, '', False, False)
            await asyncio.sleep(2)
            has_data = ticker.bid == ticker.bid or ticker.ask == ticker.ask or ticker.last == ticker.last
            ib.cancelMktData(probe)
            if has_data:
                log.info("  Live-account real-time OPRA check passed -- using market data type 1.")
            else:
                ib.reqMarketDataType(3)
                log.warning("  Live-account OPRA probe returned no data -- falling back to delayed (3).")
        except Exception as e:
            ib.reqMarketDataType(3)
            log.warning(f"  Live-account OPRA probe failed ({e}) -- falling back to delayed (3).")
    else:
        ib.reqMarketDataType(3)  # paper account has no real-time OPRA subscription
    return ib


async def qualify_ib_option(ib, root, expiry, strike, right):
    """root is the OWL/OCC option root (e.g. 'SPXW' for SPX's PM-settled weeklies) -- IBKR
    wants the underlying's own symbol ('SPX') as the contract's `symbol` field and the
    option root as a separate `tradingClass`, not the same value for both (same convention
    live/trade_ic.py already uses). Passing root straight through as `symbol` (the previous
    version here) made every single SPX contract qualification fail with Error 200 'No
    security definition has been found', regardless of strike or expiry -- confirmed live
    2026-11-24 across both a 0DTE and a 45-DTE SPX strike. This was silently breaking every
    SPX order-placement/position-reconciliation call in this file, not just strike
    resolution -- SPY/QQQ were never affected since their root already equals their
    underlying symbol."""
    und_sym = 'SPX' if root == 'SPXW' else root
    exchange = 'CBOE' if root == 'SPXW' else 'SMART'
    opt = Option(und_sym, expiry.strftime("%Y%m%d"), strike, right, exchange,
                 tradingClass=root, currency="USD", multiplier="100")
    details = await ib.reqContractDetailsAsync(opt)
    if not details:
        return None
    return details[0].contract


async def ib_option_position(ib, root, expiry, strike, right):
    """Signed held quantity for one option leg, read from IB's own account
    state (not our local state file) -- the only reliable way to tell whether
    an opening order actually filled.

    root is the OWL/OCC option root (e.g. 'SPXW' for SPX) -- IBKR reports that as the
    POSITION'S tradingClass, not its symbol (symbol is the underlying's own ticker, 'SPX').
    Matching on c.symbol == root was always False for SPX (comparing 'SPX' == 'SPXW'), so
    this never once detected an SPX position as held -- confirmed live 2026-11-27: a real,
    still-open 3-lot SPX position got reported as "never filled (expired/cancelled)" and the
    bot's own state for it was cleared, even though the position never actually closed. Same
    root cause already fixed in qualify_ib_option() on 2026-11-24 but missed here."""
    await ib.reqPositionsAsync()
    exp_str = expiry.strftime("%Y%m%d")
    for p in ib.positions():
        c = p.contract
        if (c.secType == "OPT" and c.tradingClass == root and c.right == right
                and abs(c.strike - strike) < 0.01 and c.lastTradeDateOrContractMonth == exp_str):
            return p.position
    return 0


async def open_order_still_resting(ib, order_id):
    await ib.reqAllOpenOrdersAsync()
    return any(t.order.orderId == order_id and not t.isDone() for t in ib.openTrades())


def build_combo(short_con, long_con, action_pair):
    """action_pair: (short_leg_action, long_leg_action), e.g. ('SELL','BUY') to open."""
    combo = Contract()
    combo.symbol = short_con.symbol
    combo.secType = "BAG"
    combo.currency = "USD"
    combo.exchange = "SMART"
    combo.comboLegs = [
        ComboLeg(conId=short_con.conId, ratio=1, action=action_pair[0], exchange="SMART"),
        ComboLeg(conId=long_con.conId, ratio=1, action=action_pair[1], exchange="SMART"),
    ]
    return combo


async def get_ib_leg_mids(ib, short_con, long_con):
    """Mid-price for both legs from IB's own (delayed) feed -- OWL's last-trade print is the
    wrong source for current spread value: confirmed live 2026-11-24, OWL implied a $17.61
    credit on SPXW 6600/6550P (2027-01-08) while IB's real delayed bid/ask (75.6/76.3 and
    69.6/70.3) put the real market at roughly $5.30-6.00 -- an order priced off OWL would
    simply never fill, and an exit decision made off it could trigger the profit-target or
    time-stop logic against a price nobody would actually give you. This account has no
    real-time OPRA entitlement, but the delayed feed (type 3, set once in connect_ib) is
    available and is a real, currently-quoted market -- use it instead."""
    short_t = ib.reqMktData(short_con, '', False, False)
    long_t = ib.reqMktData(long_con, '', False, False)
    await asyncio.sleep(2)
    short_mid = (short_t.bid + short_t.ask) / 2 if short_t.bid and short_t.ask and short_t.bid > 0 and short_t.ask > 0 else None
    long_mid = (long_t.bid + long_t.ask) / 2 if long_t.bid and long_t.ask and long_t.bid > 0 and long_t.ask > 0 else None
    ib.cancelMktData(short_con)
    ib.cancelMktData(long_con)
    return short_mid, long_mid


def round_to_tick(price):
    """US listed equity/index options trade in $0.05 increments below $3.00 and $0.10 at/above
    it (SPX/SPXW included) -- a raw 2-decimal round can land on an invalid tick (confirmed live
    2026-11-24: a combo limit price of -17.61 was rejected outright with Error 110 'The price
    does not conform to the minimum price variation for this contract', and the order never
    reached the book at all)."""
    tick = 0.10 if abs(price) >= 3 else 0.05
    return round(round(price / tick) * tick, 2)


def open_order(lmt_price, qty, tif="DAY"):
    o = Order()
    o.action = "BUY"  # combo convention -- legs carry real direction, see module docstring
    o.orderType = "LMT"
    o.lmtPrice = round_to_tick(lmt_price)
    o.totalQuantity = qty
    o.tif = tif
    o.transmit = True
    o.orderRef = ORDER_REF
    return o


async def manage_open_position(ib, sym, pos):
    if not DRY_RUN and pos.get("ib_close_order_id") is None:
        expiry = dt.date.fromisoformat(pos["expiry"])
        short_qty = await ib_option_position(ib, pos["root"], expiry, pos["short_strike"], "P")
        long_qty = await ib_option_position(ib, pos["root"], expiry, pos["long_strike"], "P")
        if short_qty < 0 and long_qty > 0:
            short_con = await qualify_ib_option(ib, pos["root"], expiry, pos["short_strike"], "P")
            long_con = await qualify_ib_option(ib, pos["root"], expiry, pos["long_strike"], "P")
            close_combo = build_combo(short_con, long_con, ("BUY", "SELL"))
            target_debit = pos["entry_credit"] * (1 - PROFIT_TARGET_PCT)
            close_ord = open_order(target_debit, pos["contracts"], tif="GTC")
            ib.placeOrder(close_combo, close_ord)
            pos["ib_close_order_id"] = close_ord.orderId
            await asyncio.sleep(1)
            return True, f"  [{sym}] entry order filled -- GTC profit-target close order now armed at ${target_debit:.2f}"
        if await open_order_still_resting(ib, pos.get("ib_open_order_id")):
            return True, f"  [{sym}] entry order still resting unfilled (orderId={pos.get('ib_open_order_id')}) -- checking again next run"
        # The order's local status looks terminal (not held, not resting) -- but confirmed live
        # 2026-11-25: this can still be a lie. Two SPX entries this same day showed "never
        # filled (expired/cancelled)" at exactly this point, cleared, and a fresh entry was
        # opened each time -- except the "cancelled" order had actually filled for real a few
        # seconds later, leaving TWO real 3-lot positions open that this bot never knew about
        # (paper_state.json only ever remembered the latest attempt). Before trusting "never
        # filled", explicitly cancel it (idempotent if already dead) and give IB's own position
        # feed a few seconds to catch up on a fill that may just now be landing, then do one
        # more authoritative reqPositionsAsync() check.
        try:
            for t in ib.openTrades():
                if t.order.orderId == pos.get("ib_open_order_id"):
                    ib.cancelOrder(t.order)
        except Exception:
            pass
        await asyncio.sleep(5)
        short_qty = await ib_option_position(ib, pos["root"], expiry, pos["short_strike"], "P")
        long_qty = await ib_option_position(ib, pos["root"], expiry, pos["long_strike"], "P")
        if short_qty < 0 and long_qty > 0:
            short_con = await qualify_ib_option(ib, pos["root"], expiry, pos["short_strike"], "P")
            long_con = await qualify_ib_option(ib, pos["root"], expiry, pos["long_strike"], "P")
            close_combo = build_combo(short_con, long_con, ("BUY", "SELL"))
            target_debit = pos["entry_credit"] * (1 - PROFIT_TARGET_PCT)
            close_ord = open_order(target_debit, pos["contracts"], tif="GTC")
            ib.placeOrder(close_combo, close_ord)
            pos["ib_close_order_id"] = close_ord.orderId
            await asyncio.sleep(1)
            return True, (f"  [{sym}] entry order's status said cancelled, but a broker-verified "
                           f"recheck after cancel shows the legs ARE held -- it filled for real; "
                           f"GTC profit-target close order now armed at ${target_debit:.2f}")
        return False, f"  [{sym}] entry order never filled (expired/cancelled, broker-verified flat) -- clearing, will re-evaluate entry next run"

    expiry = dt.date.fromisoformat(pos["expiry"])
    short_con = await qualify_ib_option(ib, pos["root"], expiry, pos["short_strike"], "P")
    long_con = await qualify_ib_option(ib, pos["root"], expiry, pos["long_strike"], "P")
    if short_con is None or long_con is None:
        return True, f"  [{sym}] IB couldn't qualify the leg contract(s) today -- leaving position open, will retry next run"
    short_c, long_c = await get_ib_leg_mids(ib, short_con, long_con)
    if short_c is None or long_c is None:
        return True, f"  [{sym}] couldn't fetch a clean IB delayed quote today -- leaving position open, will retry next run"
    if short_c < long_c:
        return True, f"  [{sym}] IB delayed prices look inverted (bad quote) -- skipping action today, leaving GTC order in place"

    cur_value = short_c - long_c
    entry_credit = pos["entry_credit"]
    today = dt.date.today()
    time_stop_date = dt.date.fromisoformat(pos["time_stop_date"])
    target_hit = cur_value <= entry_credit * (1 - PROFIT_TARGET_PCT)

    if not target_hit and today < time_stop_date:
        dte_left = (dt.date.fromisoformat(pos["expiry"]) - today).days
        return True, (
            f"  [{sym}] still open: entry ${entry_credit:.2f} -> IB mid ${cur_value:.2f} "
            f"(GTC profit order working at ${entry_credit*(1-PROFIT_TARGET_PCT):.2f}) -- "
            f"{dte_left}d to expiry, time-stop {pos['time_stop_date']}"
        )

    exit_reason = "profit_target" if target_hit else "time_stop"
    close_order_id = None
    exit_credit = cur_value

    if not DRY_RUN:
        if exit_reason == "time_stop":
            # cancel the resting GTC profit-target order, then force-close at a marketable
            # limit derived from IB's own delayed mid (cur_value, above) -- this used to pad
            # the limit 15% over OWL's stale last-trade print because that was the only
            # price available; now that cur_value is a real (delayed) IB mid, a much smaller
            # give-up is enough to reliably cross the spread.
            for t in ib.openTrades():
                if t.order.orderId == pos.get("ib_close_order_id"):
                    ib.cancelOrder(t.order)
            combo = build_combo(short_con, long_con, ("BUY", "SELL"))
            close_px = cur_value * 1.05
            order = open_order(close_px, pos["contracts"], tif="DAY")
            trade = ib.placeOrder(combo, order)
            close_order_id = order.orderId
            await asyncio.sleep(2)
            # Don't assume this filled just because we submitted it -- the caller
            # (run_cycle) drops this position from STATE[sym]'s list the moment this
            # function returns (keep=False), freeing a concurrency slot while the close
            # order here might still be resting or its fill unconfirmed. Same bug class
            # already found and fixed on trade_fade.py/trade_mom10.py/trade_ic.py
            # (2026-11-09/10): those set "closed"/cleared state right after
            # submission, before any fill confirmation, and real orders filled
            # minutes later than expected, well past that premature cutoff.
            # Mirror the existing pattern just below (the profit_target branch)
            # that already checks ib.openTrades() before declaring done.
            if any(t.order.orderId == close_order_id for t in ib.openTrades()):
                pos["ib_close_order_id"] = close_order_id
                return True, (f"  [{sym}] time_stop force-close order submitted (orderId={close_order_id}) "
                              f"but not yet confirmed filled -- checking again next run")
        else:
            # the GTC profit-target order should already be resting and may have
            # filled -- find it to confirm, otherwise leave it working
            resting = [t for t in ib.openTrades() if t.order.orderId == pos.get("ib_close_order_id")]
            if resting:
                return True, f"  [{sym}] OWL shows target reached (${cur_value:.2f}) but the GTC order hasn't confirmed filled yet -- checking again next run"
            close_order_id = pos.get("ib_close_order_id")

    pnl_per_contract = (entry_credit - exit_credit) * MULT
    pnl_total = pnl_per_contract * pos["contracts"]
    hedge_flag = exit_reason == "time_stop" and pnl_per_contract < 0

    append_ledger({
        "symbol": sym, "entry_date": pos["entry_date"], "exit_date": str(today),
        "expiry": pos["expiry"], "ivp": pos["ivp"], "ivp_mult": pos["ivp_mult"],
        "spot_entry": pos["spot_entry"], "vix_entry": pos["vix_entry"],
        "short_strike": pos["short_strike"], "long_strike": pos["long_strike"],
        "width": pos["width"], "entry_credit": entry_credit, "exit_credit": exit_credit,
        "contracts": pos["contracts"], "pnl_per_contract": pnl_per_contract,
        "pnl_total": pnl_total, "exit_reason": exit_reason,
        "ib_open_order_id": pos.get("ib_open_order_id"), "ib_close_order_id": close_order_id,
    })
    hedge_note = "  >>> HEDGE ADVISORY: losing time-stop exit -- consider a ~1yr ~0.8-delta deep ITM call hedge (advisory only, no order placed)" if hedge_flag else ""
    mode = " [DRY RUN -- no IB order placed]" if DRY_RUN else ""
    msg = (
        f"  [{sym}] CLOSED ({exit_reason}){mode}: entry ${entry_credit:.2f} -> ~${exit_credit:.2f}, "
        f"{pos['contracts']} contracts, est P&L ${pnl_total:+,.0f}{hedge_note}"
    )
    return False, msg


async def try_open_position(ib, sym, cfg, mins_to_close=None):
    """Returns (log_message, position_or_None) -- the caller (run_cycle) appends the
    position to STATE[sym]'s list itself; this function no longer touches STATE
    directly now that a symbol can hold more than one open position at once."""
    if mins_to_close is not None and mins_to_close < ENTRY_CUTOFF_MINUTES:
        return f"  [{sym}] {mins_to_close:.0f}min to close, inside the {ENTRY_CUTOFF_MINUTES}min cutoff -- not opening a new same-day order", None

    # A plain limit=400 call (no from_/to) silently truncates weeks before today on this
    # OWL endpoint -- confirmed live 2026-11-23: it returned bars ending 2026-11-06, which
    # fed build_daily_signals() stale spot/VIX data and produced strikes/credits computed
    # off a 17-day-old market (the same class of bug deep_history's chunked from_/to was
    # already built to work around for backtesting; it just hadn't been applied here).
    hist_start = dt.date.today() - dt.timedelta(days=550)
    hist_end = dt.date.today()
    und_df = bars_to_df(deep_history(cfg["und_sym"], hist_start, hist_end, chunk_days=60))
    vix_df = bars_to_df(deep_history("VIX", hist_start, hist_end, chunk_days=60))
    if und_df.empty or vix_df.empty:
        return f"  [{sym}] no underlying/VIX data available today -- skipping", None

    sig = build_daily_signals(und_df, vix_df)
    if sig.empty:
        return f"  [{sym}] not enough trailing history yet for a valid IVP/HV30 signal -- skipping", None

    today_row = sig.iloc[-1]
    as_of = sig.index[-1]
    ivp, vrp, spot, vix = today_row["ivp"], today_row["vrp"], today_row["spot"], today_row["vix"]

    mult = ivp_tier(ivp)
    if mult is None:
        return f"  [{sym}] no entry (as of {as_of}): IVP={ivp:.1f} < 30, hard stop", None
    if not (vrp > 1):
        return f"  [{sym}] no entry (as of {as_of}): VRP={vrp:.2f} <= 1", None

    entry_date = dt.date.today()
    expiry = next_friday_near_dte(entry_date, TARGET_DTE)
    T = (expiry - entry_date).days / 365.0
    sigma = vix / 100.0

    short_target = strike_for_put_delta(spot, TARGET_DELTA, T, sigma)
    short_sym, short_k, _ = await resolve_strike_contract_live(ib, cfg["root"], expiry, "P", short_target, entry_date)
    if short_sym is None:
        return f"  [{sym}] signal qualified (IVP={ivp:.1f}, VRP={vrp:.2f}) but couldn't resolve a short-put strike near {short_target:.0f} in OWL -- skipping", None

    width = cfg["fixed_width"] if cfg["fixed_width"] is not None else max(1, round(spot * WIDTH_PCT_OF_SPOT))
    long_target = short_k - width
    long_sym, long_k, _ = await resolve_strike_contract_live(ib, cfg["root"], expiry, "P", long_target, entry_date, exclude={short_k})
    if long_sym is None:
        return f"  [{sym}] signal qualified but couldn't resolve a long-put strike near {long_target:.0f} in OWL -- skipping", None
    if long_k == short_k:
        return f"  [{sym}] signal qualified but long-put strike resolution collided with the short strike ({short_k}) -- skipping", None

    short_con = await qualify_ib_option(ib, cfg["root"], expiry, short_k, "P")
    long_con = await qualify_ib_option(ib, cfg["root"], expiry, long_k, "P")
    if short_con is None or long_con is None:
        return f"  [{sym}] OWL signal + strikes resolved, but IB couldn't qualify the contract(s) -- skipping", None

    short_c, long_c = await get_ib_leg_mids(ib, short_con, long_con)
    if short_c is None or long_c is None or short_c < long_c:
        return f"  [{sym}] signal qualified but couldn't get a clean IB delayed quote for both legs -- skipping", None

    entry_credit = short_c - long_c
    if entry_credit <= 0:
        return f"  [{sym}] signal qualified but entry credit is non-positive (${entry_credit:.2f}) -- skipping", None

    max_loss = (width - entry_credit) * MULT
    if max_loss <= 0:
        return f"  [{sym}] signal qualified but width doesn't cover the credit -- skipping", None
    risk_cap_contracts = int((ACCOUNT * RISK_CAP_PCT) // max_loss)
    kelly_contracts = int((ACCOUNT * KELLY_BASE_PCT * mult) // max_loss)
    base_contracts = min(risk_cap_contracts, kelly_contracts)
    contracts = 0 if SCALE_MULT <= 0 else max(1, round(base_contracts * SCALE_MULT)) if base_contracts >= 1 else 0
    if contracts < 1:
        reason = f"SCALE_MULT={SCALE_MULT} scaled off" if SCALE_MULT <= 0 and base_contracts >= 1 \
            else f"position sizing rounds to 0 contracts (max_loss=${max_loss:.0f}/contract)"
        return f"  [{sym}] signal qualified but {reason} -- skipping", None

    open_order_id, close_order_id = None, None
    if not DRY_RUN:
        open_combo = build_combo(short_con, long_con, ("SELL", "BUY"))
        open_ord = open_order(-entry_credit, contracts, tif="DAY")  # negative = credit, see docstring
        open_trade = ib.placeOrder(open_combo, open_ord)
        open_order_id = open_ord.orderId
        await asyncio.sleep(2)
        # Confirm the order actually reached the book before recording a position -- an
        # outright rejection (bad tick size, contract/margin issue, etc.) cancels within this
        # same window with zero fill, and previously got recorded as an open position anyway
        # (confirmed live 2026-11-24: Error 110 cancelled the order instantly, but the bot still
        # logged "OPENED" and saved full position state for a spread that was never actually
        # opened on the broker -- manage_open_position's own entry-order-never-filled branch
        # would have cleared it on the NEXT poll, but there's no reason to ever write the wrong
        # state in the first place).
        if open_trade.orderStatus.status in ('Cancelled', 'ApiCancelled', 'Inactive') and not open_trade.orderStatus.filled:
            return (f"  [{sym}] entry order rejected before any fill (status={open_trade.orderStatus.status}) "
                    f"-- not recording a position, will re-evaluate next run"), None
        # the GTC profit-target close order is NOT submitted here -- IB rejects
        # a resting opposite-side order on a contract not yet held (Error 201).
        # manage_open_position arms it once this fill is confirmed, see the
        # FILL TRACKING note in the module docstring.

    time_stop_date = expiry - dt.timedelta(days=TIME_STOP_DTE)
    position = {
        "entry_date": str(entry_date), "expiry": str(expiry), "ivp": float(ivp), "ivp_mult": mult,
        "spot_entry": float(spot), "vix_entry": float(vix), "root": cfg["root"],
        "short_sym": short_sym, "short_strike": float(short_k),
        "long_sym": long_sym, "long_strike": float(long_k), "width": width,
        "entry_credit": float(entry_credit), "contracts": contracts,
        "time_stop_date": str(time_stop_date),
        "ib_open_order_id": open_order_id, "ib_close_order_id": close_order_id,
    }
    mode = " [DRY RUN -- no IB order placed]" if DRY_RUN else " [IB combo order submitted, awaiting fill before GTC profit-target is armed]"
    msg = (
        f"  [{sym}] OPENED{mode}: sell {short_k:.0f}P / buy {long_k:.0f}P, exp {expiry}, "
        f"credit ${entry_credit:.2f} x {contracts} contracts (IVP={ivp:.1f}x{mult}, VRP={vrp:.2f})"
    )
    return msg, position


async def run_cycle(ib, mins_to_close=None):
    """One pass over every symbol: manage every currently-open position (each is
    independent -- one failing doesn't block the others), then try one new entry if
    there's room under MAX_CONCURRENT_POSITIONS and this symbol hasn't already opened
    one today (see CONCURRENT POSITIONS in the module docstring for both caveats)."""
    today_str = str(dt.date.today())
    for sym, cfg in SYMBOLS.items():
        positions = STATE.get(sym) or []
        still_open = []
        for pos in positions:
            try:
                keep, msg = await manage_open_position(ib, sym, pos)
                log.info(msg)
                if keep:
                    still_open.append(pos)
            except Exception:
                log.exception(f"  [{sym}] cycle error managing an open position -- leaving it as-is, will retry next poll")
                still_open.append(pos)  # don't drop a position just because this poll's check blew up

        opened_today = any(p["entry_date"] == today_str for p in still_open)
        if len(still_open) >= MAX_CONCURRENT_POSITIONS:
            log.info(f"  [{sym}] at capacity ({len(still_open)}/{MAX_CONCURRENT_POSITIONS} open) -- not evaluating a new entry")
        elif opened_today:
            log.info(f"  [{sym}] already opened a position today -- not evaluating another until tomorrow")
        else:
            try:
                msg, new_pos = await try_open_position(ib, sym, cfg, mins_to_close=mins_to_close)
                log.info(msg)
                if new_pos is not None:
                    still_open.append(new_pos)
            except Exception:
                log.exception(f"  [{sym}] cycle error trying a new entry -- will retry next poll")

        STATE[sym] = still_open
    save_state(STATE)


async def run_once():
    global STATE
    STATE = load_state()
    mode_banner = "DRY RUN (bookkeeping only, no IB orders)" if DRY_RUN else f"LIVE TRADING ({TRADING_MODE}, real orders on IB account)"
    log.info(f"=== {mode_banner} -- single pass -- {dt.date.today()} -- symbols={list(SYMBOLS)} "
             f"-- max_concurrent={MAX_CONCURRENT_POSITIONS} ===")

    # DRY_RUN only skips placing/cancelling real orders (each such call is its own
    # "if not DRY_RUN" below) -- it still needs a live IB connection for contract
    # qualification and delayed quotes, which pricing has depended on since OWL's
    # last-trade prints were found unreliable for current spread value (see
    # get_ib_leg_mids's docstring). Confirmed live 2026-11-24: skipping connect_ib()
    # here left ib=None and DRY_RUN crashed the moment it reached any pricing call.
    ib = await connect_ib()
    try:
        now_et = dt.datetime.now(ET)
        mins_left = minutes_to_close(now_et) if market_status(now_et) == "open" else None
        await run_cycle(ib, mins_to_close=mins_left)
    finally:
        if ib is not None and ib.isConnected():
            ib.disconnect()
    log.info(f"state saved to {STATE_FILE.name}, closed trades logged to {LEDGER_FILE.name}")


async def run_forever():
    global STATE
    STATE = load_state()
    mode_banner = "DRY RUN (bookkeeping only, no IB orders)" if DRY_RUN else f"LIVE TRADING ({TRADING_MODE}, real orders on IB account)"
    log.info(f"=== {mode_banner} -- starting up, polling every {POLL_SECONDS_OPEN}s during market hours "
             f"-- SCALE_MULT={SCALE_MULT} -- symbols={list(SYMBOLS)} "
             f"-- max_concurrent={MAX_CONCURRENT_POSITIONS} ===")

    ib = None
    try:
        while True:
            now_et = dt.datetime.now(ET)
            status = market_status(now_et)

            if status != "open":
                if ib is not None and ib.isConnected():
                    ib.disconnect()
                    ib = None
                log.info(f"market {status} ({now_et:%Y-%m-%d %H:%M %Z}) -- idling {POLL_SECONDS_CLOSED}s")
                await asyncio.sleep(POLL_SECONDS_CLOSED)
                continue

            if ib is None or not ib.isConnected():
                # Same as run_once -- DRY_RUN still needs a live connection for quotes/
                # qualification, it just skips real order placement separately below.
                try:
                    ib = await connect_ib()
                except Exception:
                    log.exception(f"IB connect failed -- retrying in {IB_RECONNECT_BACKOFF}s")
                    await asyncio.sleep(IB_RECONNECT_BACKOFF)
                    continue

            mins_left = minutes_to_close(now_et)
            await run_cycle(ib, mins_to_close=mins_left)
            await asyncio.sleep(POLL_SECONDS_OPEN)
    finally:
        if ib is not None and ib.isConnected():
            ib.disconnect()


if __name__ == "__main__":
    if "--once" in sys.argv:
        asyncio.run(run_once())
    else:
        try:
            asyncio.run(run_forever())
        except KeyboardInterrupt:
            log.info("stopped (KeyboardInterrupt)")
