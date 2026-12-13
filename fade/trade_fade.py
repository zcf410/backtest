"""
Live (paper) execution of the opening-range-fade credit spread strategy,
matching the rules in report.html exactly:

  Range:    high/low of 09:30-11:00 ET underlying 1-min bars.
  Breakout: first 1-min bar CLOSE beyond either edge, scanning from 11:00.
            If that first breakout happens within 10 min of 11:00 (i.e. at
            or before 11:10), the whole symbol is skipped for the day --
            NOT "wait for a later breakout". This exact semantic (skip-day,
            not shift-the-scan-window) is what was backtested; the two are
            not equivalent and the shifted-window variant backtests worse.
  Entry:    1 minute after the breakout bar. Sell the vertical anchored at
            the OTHER (untouched) edge:
              broke high -> sell put spread anchored below range_lo
              broke low  -> sell call spread anchored above range_hi
            SPX: anchor +10pt, width 20pt, 3 contracts/trade.
            QQQ: anchor  +0pt, width 20pt, 6 contracts/trade.
  Filter:   None on credit size. An earlier version skipped SPX entries when
            net credit > $2.00 (elevated-IV proxy); retired once the 10-min
            delay rule above was added -- it already removes most of what
            made high-credit days risky, and by then the credit filter was
            just cutting ~$5,000 of profitable trades in backtest. See
            report.html dek for the full writeup ("Scenario A").
  Exit:     Buy back when cost-to-close <= $0.005 (full decay), else flatten
            by market order ~2 min before the 16:00 ET close.

Data source (see DATA_SOURCE below):
  - 'ibkr': strikes + bid/ask both via IBKR market data. Paper accounts
    without a live option subscription get delayed/sparse quotes.
  - 'owl': strikes still discovered via IBKR (free reference data, not
    gated by subscription), but the actual price comes from the OWL bars
    API using LAST-TRADE on both legs (OWL has no bid/ask) -- same pricing
    convention the 2yr backtest itself used. Order placement always goes
    through IBKR either way; OWL is data-only.

Safety:
  - TRADING_MODE (env var, 'paper' default or 'live') controls which TWS port connects,
    and connect() checks the actual account against it in BOTH directions -- paper mode
    refuses a non-"D..." account, live mode refuses a "D..." (paper-looking) account.
    Real orders on a live account require TRADING_MODE=live AND DRY_RUN=False together.
  - DRY_RUN=True by default: computes and logs every signal, strike,
    credit, and order it WOULD place, but never calls placeOrder. Flip to
    False only after reviewing a dry-run session's log.
  - One entry per symbol per day, tracked in-memory (and re-derivable from
    today's bars on restart, since the breakout rule is deterministic).

Run: python3 trade_fade.py   (foreground; logs to stdout and trade_fade.log)
      Runs indefinitely -- it does NOT exit at market close or on weekends.
      Outside 09:30-16:00 ET on a weekday it idles (checking in every
      IDLE_POLL_SECS) and resets SPX/QQQ state fresh at the start of each new
      trading day. It also detects and recovers from a dropped/overnight TWS
      connection on its own (reconnects, then re-qualifies contracts) rather
      than requiring a manual restart. Stop it with Ctrl+C.
"""
import json
import logging
import os
import sys
import time as pytime
from dataclasses import dataclass, field, asdict
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import urllib.error
import urllib.parse
import urllib.request

from ib_insync import IB, Index, Stock, Option, Bag, ComboLeg, Order, LimitOrder, MarketOrder, util

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
# TRADING_MODE is the one switch for going live: edit config.py at the repo root
# (shared by all 4 bots) and restart.
# It drives three things together, on purpose, so they can't drift out of sync:
#   - which TWS port connect() dials (7497 paper / 7496 live)
#   - the account-type check in connect() -- it now checks BOTH directions: paper mode
#     refuses to proceed on anything but a "D..." paper account (unchanged from before),
#     and live mode refuses to proceed if the connected account LOOKS like a paper account
#     -- so a stale/misconfigured TRADING_MODE can never silently run against the wrong book.
#   - DATA_SOURCE's starting preference (see below) -- paper keeps OWL-primary (IBKR paper
#     accounts have no live option entitlement, see OWL_TOKEN_FILE below); live prefers IBKR's
#     own market data and only falls back to OWL if IBKR data isn't actually coming through.
# DRY_RUN stays a SEPARATE, independent gate -- flipping TRADING_MODE to 'live' alone does not
# place real orders; DRY_RUN=False is still required on top of that, deliberately, so going live
# is never a one-variable accident.
TRADING_MODE = config.TRADING_MODE.strip().lower()
if TRADING_MODE not in ('paper', 'live'):
    raise SystemExit(f"TRADING_MODE must be 'paper' or 'live', got {TRADING_MODE!r}")

DATA_SOURCE = 'owl'       # Starting preference; live mode may flip this to 'ibkr' at connect time
                            # (see connect() below) if IBKR's own market data checks out for this
                            # account. Both paths stay implemented either way:
                            #   'ibkr': underlying bars + option bid/ask via IBKR market data (type set by
                            #           connect() below -- delayed(3) on paper, live(1) on a live account).
                            #   'owl':  underlying bars + option LAST-TRADE prices via the OWL bars API
                            #           (https://owl-...-run.app), bypassing IBKR market data entirely.
                            #           No bid/ask from OWL -- net_credit/cost_to_close use last-trade on
                            #           both legs instead, same convention the 2yr backtest itself used.
                            #   Order PLACEMENT always goes through IBKR regardless of this setting; OWL is
                            #   data-only and has no trading capability.
OWL_BASE = 'https://owl-336052484516.us-central1.run.app'
OWL_TOKEN_FILE = config.OWL_TOKEN_FILE   # JWT from the OWL /developer page; short-lived, re-issue as needed. Shared by all 4 bots -- see config.py at repo root.
OWL_OCC_ROOT = {'SPX': 'SPXW', 'QQQ': 'QQQ'}                # OCC root per symbol, matching the local backtest's own contract naming.

# DRY_RUN is independently configurable, same as TRADING_MODE -- edit config.py and restart.
# With TRADING_MODE=live, DRY_RUN=False is the ONLY gate on real order placement --
# TRADING_MODE=live + DRY_RUN=False together place real live orders.
DRY_RUN = bool(config.DRY_RUN)
HOST = '127.0.0.1'
PORT = 7496 if TRADING_MODE == 'live' else 7497   # 7497 = TWS paper port, 7496 = TWS live port.
CLIENT_ID = 42
ORDER_REF = 'fade'                # tags every order this bot places (see trade_mom10.py for why this matters:
                                   # same account runs multiple strategies on the same SPX/QQQ 0DTE universe,
                                   # so anything doing its own position reconciliation needs orderRef to tell
                                   # whose fill is whose).
# Per-strategy sizing multiplier -- set FADE_SCALE in config.py (repo root) to scale this
# strategy's position size up or down relative to its normal CONTRACTS sizing without touching code.
# 1.0 = unchanged, 0.5 = half size (still floors to 1 if > 0), 0 = scaled off entirely.
# See config.py for how this is set across all 4 bots at once.
SCALE_MULT = float(getattr(config, 'FADE_SCALE', 1.0))

NY = ZoneInfo('America/New_York')
# Which symbols the bot trades -- configurable via FADE_SYMBOLS in config.py
# (comma-separated, e.g. 'SPX' to run SPX only), same pattern as DRY_RUN/FADE_SCALE
# above. Defaults to both. Restricted to SPX/QQQ: those are the only symbols with a
# calibrated ANCHOR/CONTRACTS entry below and matching contract-construction logic
# (underlying_contract(), trading_class selection, OWL_OCC_ROOT) elsewhere in this file --
# adding a new symbol needs all of those filled in too, not just this list.
_SUPPORTED_SYMBOLS = ('SPX', 'QQQ')
SYMBOLS = tuple(s.strip().upper() for s in config.FADE_SYMBOLS.split(',') if s.strip())
_unsupported = [s for s in SYMBOLS if s not in _SUPPORTED_SYMBOLS]
if _unsupported:
    raise SystemExit(f'FADE_SYMBOLS has unsupported symbol(s) {_unsupported}; only {_SUPPORTED_SYMBOLS} are calibrated.')
if not SYMBOLS:
    raise SystemExit('FADE_SYMBOLS resolved to an empty symbol list.')
WIDTH = 20.0
ANCHOR = {'SPX': 10.0, 'QQQ': 0.0}
CONTRACTS = {'SPX': 3, 'QQQ': 6}
# Commission estimate for P&L logging -- $/contract/leg, empirical from live IBKR paper
# fills (CommissionReport), not a guess: SPX $1.22 (6 fills sampled, tight 1.19-1.28 --
# CBOE-exclusive listing, no competing-exchange rebate routing); QQQ $0.32 (14 fills
# sampled, noisier -0.38 to +0.80 -- SMART-routed across competing options exchanges with
# maker/taker rebates, so treat as a rougher estimate). 4 legs per round trip (sell+buy at
# entry, buy+sell at exit). Used only for the P&L figure logged/recorded below -- NOT part
# of any entry/exit trading decision, so an imprecise estimate here can't cause a bad order.
COMMISSION_PER_CONTRACT_LEG = {'SPX': 1.22, 'QQQ': 0.32}
LEGS_PER_ROUNDTRIP = 4


def estimate_commission(symbol, qty):
    return COMMISSION_PER_CONTRACT_LEG[symbol] * LEGS_PER_ROUNDTRIP * qty


# Skip entries whose net credit is too thin to be worth the round-trip. Tested in backtest
# (trades_fade_sized.csv, 525 trades, 2yr split-half checked) net of the commission rate
# above: these trades contributed only ~$748/$51,291 (~1.5%) of total net profit, almost all
# of it from the same handful of cents of edge the commission already eats most of, and none
# of the strategy's real tail-risk losses ever came from a low-credit trade -- so this filter
# gives up very little P&L while cutting the trades most exposed to slippage/commission noise
# in practice (last-trade OWL pricing, no real NBBO).
MIN_CREDIT = 0.10
MIN_DELAY_MIN = 10
RANGE_START = dtime(9, 30)
RANGE_END = dtime(11, 0)     # exclusive-ish: bars with time < 11:00 make up the range
BREAKOUT_SCAN_START = dtime(11, 0)
EOD_FLATTEN_TIME = dtime(15, 55)  # 15:45 -> 15:58 -> 15:55 (2026-12-08) -- backtest
                                   # (eod_flatten_sweep.json, 136 non-zeroed trades, 10min
                                   # filter applied, split-half checked) showed forcing the
                                   # flatten at 15:45 instead of letting positions keep decaying
                                   # cost -$17,430 combined vs waiting to the literal end of day
                                   # (+$15); 15:55 is the middle ground -- most of the gain
                                   # (-$6,156, vs -$3,864 at 15:58) while keeping 5min of retry
                                   # buffer before MARKET_CLOSE instead of 15:58's ~2min.
MARKET_CLOSE = dtime(16, 0)       # MARKET_CLOSE -- 5min of buffer to absorb an Error 10349
                                   # false-cancel retry cycle (each is ~30-90s) while the
                                   # exchange is still open to actually execute a fill. Once
                                   # past MARKET_CLOSE the main loop stops calling check_exit
                                   # for the rest of the day (see the `if not is_market_hours`
                                   # branch below), so a flatten that doesn't land in that
                                   # narrow window just sits unmanaged until expiration. A
                                   # version of this flatten time at 15:58 (~2min buffer) hit
                                   # exactly this failure mode live on 2026-11-16 (QQQ's
                                   # zeroed-out flatten got an Error 10349 false-cancel with no
                                   # time left to retry) -- 15:55's extra 3min is meant to make
                                   # that same failure less likely to run out of runway, though
                                   # it is not a guarantee at any flatten time short of giving up
                                   # the backtested gain entirely.
POLL_SECS = 20
IDLE_POLL_SECS = 300       # how often to check in while outside market hours (nights/weekends)
RECONNECT_WAIT_SECS = 60   # backoff between reconnect attempts if TWS drops or isn't reachable
FILL_TIMEOUT_SECS = 30     # how long to wait for a real entry order to confirm filled before giving up
ZERO_OUT_THRESH = 0.01   # matches ic/trade_ic.py's threshold
STALE_FLATTEN_SECS = 180   # give up retrying a resting flatten order after this long if the
                           # spread is still ~0 to close (see check_exit's stale-order branch)
STATUS_FILE = Path(__file__).parent / 'status.json'

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[logging.FileHandler('trade_fade.log'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('fade')

# Separate, trade-events-only log: just entries and exits, none of the
# connection/quote-polling noise that fills trade_fade.log. Also does NOT
# propagate to the root handlers above, so it won't duplicate into
# trade_fade.log or stdout -- `log.info(...)` calls at the entry/exit sites
# still cover that.
TRADES_LOG_FILE = Path(__file__).parent / 'trades.log'
TRADES_JSON_FILE = Path(__file__).parent / 'trades.json'
trade_log = logging.getLogger('fade.trades')
trade_log.setLevel(logging.INFO)
trade_log.propagate = False
trade_log.addHandler(logging.FileHandler(TRADES_LOG_FILE))
trade_log.handlers[-1].setFormatter(logging.Formatter('%(asctime)s %(message)s'))

trade_events = []  # in-memory list of trade dicts, mirrored to TRADES_JSON_FILE for the dashboard


def record_trade_event(event: dict):
    """Log one entry/exit event to trades.log and trades.json (for the UI)."""
    event = {'logged_at': now_ny().strftime('%Y-%m-%d %H:%M:%S ET'), **event}
    trade_events.append(event)
    trade_log.info(json.dumps(event))
    tmp = TRADES_JSON_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(trade_events, indent=2))
    tmp.replace(TRADES_JSON_FILE)


@dataclass
class DayState:
    range_hi: float = None
    range_lo: float = None
    range_ready: bool = False
    breakout_side: str = None       # 'high' | 'low' | None
    breakout_time: datetime = None
    day_skipped: bool = False       # breakout happened within the 10-min dead zone
    day_resolved: bool = False      # we've made a final determination (skip or breakout found)
    entered: bool = False
    position: dict = field(default_factory=dict)  # short/long contracts, credit, etc.
    closed: bool = False
    last_quote_note: str = None     # human-readable note on quote attempts, for the UI
    last_underlying: float = None
    notes: list = field(default_factory=list)   # [(time_str, message)], newest last


def add_note(state: DayState, msg: str, max_len=12):
    state.notes.append((now_ny().strftime('%H:%M:%S'), msg))
    if len(state.notes) > max_len:
        state.notes.pop(0)


def now_ny():
    return datetime.now(NY)


def connect():
    global DATA_SOURCE
    ib = IB()
    ib.connect(HOST, PORT, clientId=CLIENT_ID, readonly=False)
    accounts = ib.managedAccounts()
    log.info(f'Connected. Managed accounts: {accounts}')
    is_paper = bool(accounts) and all(a.startswith('D') for a in accounts)

    # Bidirectional: TRADING_MODE declares intent, the actual connected account must match it
    # in EITHER direction. This is what makes a stale/misconfigured TRADING_MODE fail loudly
    # instead of silently running paper logic against a live account or vice versa.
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

    if TRADING_MODE == 'paper':
        log.info('Paper-account check passed.')
        # This paper account has no live OPRA/CBOE option quote subscription --
        # request delayed data as a fallback (type 3 = delayed, used automatically
        # when live (1) isn't entitled for a given contract).
        ib.reqMarketDataType(3)
        log.info('Market data type set to delayed (3) as fallback for unsubscribed live feeds.')
    else:
        log.warning('=' * 70)
        log.warning(f'LIVE ACCOUNT CONNECTED: {accounts}  (TRADING_MODE=live)')
        log.warning(f'DRY_RUN={DRY_RUN}  -- {"no orders will be placed" if DRY_RUN else "REAL ORDERS WILL BE PLACED"}')
        log.warning('=' * 70)
        # Live account: request real-time data (type 1), not the paper fallback.
        ib.reqMarketDataType(1)
        log.info('Market data type set to live (1) -- using real entitlements on this account.')
        # Prefer IBKR's own market data in live mode -- OWL stays the fallback, not the default,
        # since a live account (unlike paper) should actually have real option entitlements.
        # Probe with a real contract/quote rather than just trusting reqMarketDataType(1) above
        # (that call succeeds regardless of whether any data actually arrives).
        try:
            probe = Index('SPX', 'CBOE', 'USD')
            ib.qualifyContracts(probe)
            ticker = ib.reqMktData(probe, '', False, False)
            ib.sleep(2)
            has_data = ticker.last == ticker.last or ticker.close == ticker.close  # not NaN
            ib.cancelMktData(probe)
            if has_data:
                DATA_SOURCE = 'ibkr'
                log.info('Live-account IBKR market data check passed -- DATA_SOURCE=ibkr.')
            else:
                DATA_SOURCE = 'owl'
                log.warning('Live-account IBKR market data probe returned no data -- '
                            'falling back to DATA_SOURCE=owl.')
        except Exception as e:
            DATA_SOURCE = 'owl'
            log.warning(f'Live-account IBKR market data probe failed ({e}) -- '
                        f'falling back to DATA_SOURCE=owl.')
    return ib


def underlying_contract(ib, symbol):
    if symbol == 'SPX':
        c = Index('SPX', 'CBOE', 'USD')
    else:
        c = Stock('QQQ', 'SMART', 'USD')
    ib.qualifyContracts(c)
    return c


def fetch_today_bars(ib, contract):
    bars = ib.reqHistoricalData(
        contract, endDateTime='', durationStr='1 D', barSizeSetting='1 min',
        whatToShow='TRADES', useRTH=True, formatDate=2, keepUpToDate=False,
    )
    today = now_ny().date()
    out = []
    for b in bars:
        d = b.date
        if d.tzinfo is None:
            d = d.replace(tzinfo=NY)
        else:
            d = d.astimezone(NY)
        if d.date() != today:
            # Pre-market (or a request that otherwise falls back to the prior
            # completed session): reqHistoricalData can hand back yesterday's
            # full RTH session here. Treating those bars as "today" would let
            # a stale range/breakout get locked in before today's real
            # session even opens -- so drop anything not dated today.
            continue
        out.append({'t': d, 'o': b.open, 'h': b.high, 'l': b.low, 'c': b.close})
    return out


def owl_get_bars(symbol, period='1m', limit=None, from_=None, to=None, timeout=25):
    """Direct OWL bars fetch -- deliberately no local persistent cache (unlike
    credit_spread/owl_client.py, whose sqlite cache has no TTL check and would
    serve the first-ever response forever on repeated live polling). OWL's own
    server-side cache already has a real TTL (60s for 1m bars per its docs),
    so this just re-reads the token file and hits the network every call."""
    token = OWL_TOKEN_FILE.read_text().strip()
    params = {'symbol': symbol, 'period': period}
    if limit is not None:
        params['limit'] = limit
    if from_ is not None:
        params['from'] = from_
    if to is not None:
        params['to'] = to
    url = f'{OWL_BASE}/api/v1/user/bars?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def fetch_today_bars_owl(symbol):
    """Same return shape as fetch_today_bars() (list of {'t','o','h','l','c'}
    dicts, today-only, NY-aware) but sourced from OWL instead of IBKR.

    Uses an explicit from/to date range, NOT limit=N -- limit returns the N
    MOST RECENT bars, which is fine for SPX (regular hours only, ~390
    bars/day) but silently broke for QQQ: it trades extended hours too, so
    by mid/late session a fixed limit=500 window no longer reached back to
    the 09:30 ET range period at all (0 range bars, range never finalized).
    Dedupe by calendar MINUTE, not exact timestamp -- OWL re-emits the same
    just-closed 1m candle 2-3 times with different sub-second timestamps
    (e.g. 18:42:00, 18:42:00.865, 18:42:00.963, identical OHLC each time).
    Keying on the exact timestamp let all of those through as "distinct"
    bars, inflating a 90-minute window to 500+ entries and burning through
    the fetch limit long before reaching enough DISTINCT minutes."""
    today = now_ny().date()
    tomorrow = today + timedelta(days=1)
    # 5000 is OWL's documented max. 'limit' means "most recent N" even with from/to set (it
    # counts back from now, not from the start of the range) -- QQQ's extended-hours trading
    # plus ~3-4x redundant same-minute emissions means anything less than the max can fail to
    # reach back to the 09:30 ET range window at all later in the day. SPX (regular hours only,
    # no redundancy observed) comfortably fits in a small fraction of this.
    data = owl_get_bars(symbol, period='1m', limit=5000, from_=str(today), to=str(tomorrow))
    seen = {}
    for b in data.get('bars', []):
        d = datetime.fromtimestamp(b['t'] / 1000, tz=ZoneInfo('UTC')).astimezone(NY)
        if d.date() != today:
            continue
        minute = d.replace(second=0, microsecond=0)
        seen[minute] = {'t': minute, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c']}
    return sorted(seen.values(), key=lambda b: b['t'])


def owl_occ_symbol(symbol, expiry_ymd, right, strike):
    """Build the OCC-format symbol OWL expects, e.g. O:SPXW251104P07625000 --
    identical convention to the local backtest sqlite's own contract column.
    expiry_ymd may be IBKR-style 8-digit YYYYMMDD (what callers already have
    in scope from build_option/get_strikes) or the 6-digit YYMMDD OCC itself
    uses -- normalized here so callers don't need to think about it."""
    root = OWL_OCC_ROOT[symbol]
    yymmdd = expiry_ymd[2:] if len(expiry_ymd) == 8 else expiry_ymd
    strike_code = f'{int(round(strike * 1000)):08d}'
    return f'O:{root}{yymmdd}{right}{strike_code}'


def owl_last_price(symbol, expiry_ymd, right, strike):
    """Most recent 1-min bar's close for one option leg, or None if OWL has
    nothing recent for it (thin/no prints, bad strike, etc)."""
    occ = owl_occ_symbol(symbol, expiry_ymd, right, strike)
    try:
        data = owl_get_bars(occ, period='1m', limit=5)
    except Exception as e:
        log.warning(f'{symbol}: OWL fetch failed for {occ} ({e}).')
        return None
    bars = data.get('bars', [])
    if not bars:
        return None
    return sorted(bars, key=lambda b: b['t'])[-1]['c']


def update_range_and_breakout(state: DayState, bars):
    if not bars:
        return
    range_bars = [b for b in bars if RANGE_START <= b['t'].time() < RANGE_END]
    state.last_underlying = bars[-1]['c']
    # Only finalize once the window has actually CLOSED (now >= 11:00 ET) -- a bar-count
    # threshold alone (old: len(range_bars) >= 80) could and did fire early: a 90-minute
    # window can accumulate 80 bars by 10:50 ET if nothing is missing, locking in a range
    # that's missing its last 10 minutes. On 2026-11-05 that produced a false SPX breakout:
    # the stored (early-locked) low was 7440.01, but the true 09:30-11:00 low was 7394.02 --
    # the 11:00 close (7427.51) broke the stale low but never broke the real one. The bar-count
    # check is kept as a data-quality floor (OWL/IBKR occasionally miss a print or two), not as
    # a way to finish early.
    if now_ny().time() >= RANGE_END and len(range_bars) >= 80 and not state.range_ready:
        state.range_hi = max(b['h'] for b in range_bars)
        state.range_lo = min(b['l'] for b in range_bars)
        state.range_ready = True
        msg = f'Range set: hi={state.range_hi:.2f} lo={state.range_lo:.2f} ({len(range_bars)} bars)'
        log.info(msg)
        add_note(state, msg)

    if not state.range_ready or state.day_resolved:
        return

    scan_bars = [b for b in bars if b['t'].time() >= BREAKOUT_SCAN_START]
    for b in scan_bars:
        if b['c'] > state.range_hi:
            side, btime = 'high', b['t']
        elif b['c'] < state.range_lo:
            side, btime = 'low', b['t']
        else:
            continue
        minutes_from_1100 = (btime.hour * 60 + btime.minute) - 11 * 60
        state.day_resolved = True
        if minutes_from_1100 <= MIN_DELAY_MIN:
            state.day_skipped = True
            msg = (f'Breakout at {btime.strftime("%H:%M")} is within {MIN_DELAY_MIN}min '
                   f'of 11:00 -> SKIPPING this symbol for today (early-breakout filter).')
            log.info(msg)
            add_note(state, msg)
        else:
            state.breakout_side = side
            state.breakout_time = btime
            msg = (f'Valid breakout: side={side} at {btime.strftime("%H:%M")} '
                   f'(close {b["c"]:.2f} vs hi={state.range_hi:.2f} lo={state.range_lo:.2f})')
            log.info(msg)
            add_note(state, msg)
        break


def nearest_strike(strikes, target):
    return min(strikes, key=lambda s: abs(s - target))


def get_strikes(ib, symbol, trading_class, expiry, right):
    underlying = underlying_contract(ib, symbol)
    chains = ib.reqSecDefOptParams(underlying.symbol, '', underlying.secType, underlying.conId)
    chain = next((c for c in chains if c.tradingClass == trading_class and expiry in c.expirations), None)
    if chain is None:
        chain = next((c for c in chains if c.tradingClass == trading_class), None)
    if chain is None:
        raise RuntimeError(f'No option chain found for {symbol} tradingClass={trading_class}')
    return sorted(chain.strikes)


def build_option(symbol, trading_class, expiry, strike, right):
    exchange = 'CBOE' if symbol == 'SPX' else 'SMART'
    return Option(symbol, expiry, strike, right, exchange, tradingClass=trading_class, currency='USD', multiplier='100')


def quote_mid(ib, contract, timeout=8):
    ticker = ib.reqMktData(contract, '', False, False)
    deadline = pytime.time() + timeout
    while pytime.time() < deadline:
        ib.sleep(0.5)
        if ticker.bid is not None and ticker.ask is not None and ticker.bid > 0 and ticker.ask > 0:
            break
    bid = ticker.bid if ticker.bid and ticker.bid > 0 else None
    ask = ticker.ask if ticker.ask and ticker.ask > 0 else None
    last = ticker.last if ticker.last and ticker.last > 0 else None
    ib.cancelMktData(contract)
    return {'bid': bid, 'ask': ask, 'last': last}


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


def _check_real_combo_fill(ib, short_c, long_c):
    """Sum today's executions tagged with our own ORDER_REF for this exact combo's two legs --
    the only reliable way to tell a genuinely-cancelled entry order from one whose local status
    lied (see the Error 10349 note at this function's call site in try_enter)."""
    fills = [f for f in ib.reqExecutions() if f.execution.orderRef == ORDER_REF]
    short_fills = [f for f in fills if f.contract.conId == short_c.conId and f.execution.side == 'SLD']
    long_fills = [f for f in fills if f.contract.conId == long_c.conId and f.execution.side == 'BOT']
    if not short_fills or not long_fills:
        return None
    short_qty = sum(f.execution.shares for f in short_fills)
    long_qty = sum(f.execution.shares for f in long_fills)
    short_avg = sum(f.execution.price * f.execution.shares for f in short_fills) / short_qty
    long_avg = sum(f.execution.price * f.execution.shares for f in long_fills) / long_qty
    qty = min(short_qty, long_qty)
    net_credit = short_avg - long_avg
    return qty, net_credit


def reconcile_existing_positions(ib, states, today_str):
    """On (re)connect, fold any credit-vertical combo already open in the account for today's
    expiry into DayState if this process has no record of it -- e.g. left over from a prior
    instance that filled an entry (possibly via the broker-verified-late-fill path) and then got
    restarted before exiting. Without this, a restart silently orphans a real fill: DayState
    always starts fresh, so no exit logic would ever manage it again for the rest of the day.
    Added 2026-11-10 after live monitoring caught exactly this gap: trade_mom10.py and
    trade_ic.py both already had this, trade_fade.py did not.

    SCOPED STRICTLY to fade's own fills via ORDER_REF: this account runs other strategies
    against the same SPX/QQQ 0DTE universe -- a long option position here is not necessarily
    fade's (e.g. an Iron Condor leg looks the same shape)."""
    today_compact = today_str.replace('-', '')
    try:
        positions = ib.positions()
        fills = ib.reqExecutions()
    except Exception as e:
        log.error(f'reconcile: failed to fetch positions/executions ({e}); skipping reconciliation this connection.')
        return

    our_fills = [f for f in fills if f.execution.orderRef == ORDER_REF]
    held_conids = {p.contract.conId: p for p in positions
                   if p.contract.secType == 'OPT' and p.contract.lastTradeDateOrContractMonth == today_compact
                   and p.position != 0}

    for sym, state in states.items():
        if state.entered:
            continue
        short_fill = next((f for f in our_fills if f.contract.conId in held_conids
                            and f.contract.symbol == sym and f.execution.side == 'SLD'), None)
        long_fill = next((f for f in our_fills if f.contract.conId in held_conids
                           and f.contract.symbol == sym and f.execution.side == 'BOT'), None)
        if short_fill is None or long_fill is None:
            continue  # no fade position open for this symbol right now

        short_c, long_c = short_fill.contract, long_fill.contract
        short_fills = [f for f in our_fills if f.contract.conId == short_c.conId and f.execution.side == 'SLD']
        long_fills = [f for f in our_fills if f.contract.conId == long_c.conId and f.execution.side == 'BOT']
        short_qty = sum(f.execution.shares for f in short_fills)
        long_qty = sum(f.execution.shares for f in long_fills)
        short_avg = sum(f.execution.price * f.execution.shares for f in short_fills) / short_qty
        long_avg = sum(f.execution.price * f.execution.shares for f in long_fills) / long_qty
        qty = min(short_qty, long_qty)
        net_credit = short_avg - long_avg

        state.entered = True
        state.position = {
            'short': short_c, 'long': long_c, 'short_strike': short_c.strike, 'long_strike': long_c.strike,
            'qty': qty, 'credit': net_credit, 'right': short_c.right,
        }
        msg = (f'{sym}: RECONCILED existing combo from a prior instance -- {qty:.0f}x '
               f'{short_c.strike}/{long_c.strike} {short_c.right} @ {net_credit:.2f} credit (now under normal exit management)')
        log.info(msg)
        add_note(state, msg)


def try_enter(ib, symbol, state: DayState):
    if state.entered or state.day_skipped or state.breakout_time is None:
        return
    entry_trigger = state.breakout_time + timedelta(minutes=1)
    if now_ny() < entry_trigger:
        return

    # Re-check real broker state before ever submitting a new order, not just once after a
    # single failed wait_fill. Confirmed live on 2026-11-10: a "cancelled" order can still fill
    # for real several minutes later (IBKR's cancelOrder isn't instantaneous -- a resting order
    # can match in the gap), well past any short post-submission check window. Without this,
    # every poll that still sees state.entered=False submits ANOTHER order on top of one that
    # might yet land for real -- this is exactly how QQQ went 3x->15x and SPX went 3x->6x today
    # despite the narrower post-submission check already in place below.
    if not DRY_RUN:
        reconcile_existing_positions(ib, {symbol: state}, now_ny().strftime('%Y-%m-%d'))
        if state.entered:
            return

    trading_class = 'SPXW' if symbol == 'SPX' else 'QQQ'
    expiry = now_ny().strftime('%Y%m%d')
    anchor = ANCHOR[symbol]
    width = WIDTH

    if state.breakout_side == 'high':
        right = 'P'
        short_target = state.range_lo - anchor
        long_target = short_target - width
    else:
        right = 'C'
        short_target = state.range_hi + anchor
        long_target = short_target + width

    try:
        strikes = get_strikes(ib, symbol, trading_class, expiry, right)
    except Exception as e:
        log.error(f'{symbol}: failed to fetch strikes ({e}); will retry next poll.')
        return

    short_strike = nearest_strike(strikes, short_target)
    long_strike = nearest_strike(strikes, long_target)
    if short_strike == long_strike:
        log.error(f'{symbol}: short/long strike collided ({short_strike}); aborting entry, marking day done.')
        state.entered = True
        return

    short_c = build_option(symbol, trading_class, expiry, short_strike, right)
    long_c = build_option(symbol, trading_class, expiry, long_strike, right)
    try:
        ib.qualifyContracts(short_c, long_c)
    except Exception as e:
        log.error(f'{symbol}: contract qualification failed ({e}); will retry next poll.')
        return

    if DATA_SOURCE == 'owl':
        # Strike discovery/qualification above still goes through IBKR (free
        # reference-data calls, not gated by market-data entitlement) -- only
        # the actual PRICE comes from OWL here. Last-trade on both legs, same
        # convention the 2yr backtest itself used (no bid/ask from OWL).
        short_last = owl_last_price(symbol, expiry, right, short_strike)
        long_last = owl_last_price(symbol, expiry, right, long_strike)
        qnote = f'[OWL] short {short_strike}{right} last={short_last}  |  long {long_strike}{right} last={long_last}'
        log.info(f'{symbol}: {qnote}')
        state.last_quote_note = qnote
        if short_last is None or long_last is None:
            msg = f'{symbol}: OWL has no recent last-trade for one or both legs yet; will retry.'
            log.warning(msg)
            add_note(state, 'Waiting on OWL prices: ' + qnote)
            return
        net_credit = round(short_last - long_last, 2)
    else:
        short_q = quote_mid(ib, short_c)
        long_q = quote_mid(ib, long_c)
        qnote = f'short {short_strike}{right} bid={short_q["bid"]} ask={short_q["ask"]} last={short_q["last"]}  |  long {long_strike}{right} bid={long_q["bid"]} ask={long_q["ask"]} last={long_q["last"]}'
        log.info(f'{symbol}: {qnote}')
        state.last_quote_note = qnote

        if short_q['bid'] is None or long_q['ask'] is None:
            msg = f'{symbol}: no usable bid/ask yet (paper data delayed/sparse for these strikes); will retry.'
            log.warning(msg)
            add_note(state, 'Waiting on quotes: ' + qnote)
            return

        net_credit = round(short_q['bid'] - long_q['ask'], 2)

    if net_credit <= 0:
        msg = f'{symbol}: computed net credit {net_credit} <= 0; skipping (bad/crossed quotes).'
        log.warning(msg)
        add_note(state, msg)
        return

    if net_credit < MIN_CREDIT:
        # Not a permanent skip -- keep polling and re-checking credit on subsequent polls,
        # same as the bad/crossed-quotes case above. Note this differs from how the backtest
        # validated this filter (one fixed check 1min after breakout, not a retry loop), so
        # live behavior can end up entering later in the day at a higher credit than the
        # backtest ever modeled for this filter.
        msg = f'{symbol}: net credit {net_credit:.2f} < ${MIN_CREDIT:.2f} minimum; skipping for now, will recheck next poll.'
        log.info(msg)
        add_note(state, msg)
        return

    base_qty = CONTRACTS[symbol]
    qty = 0 if SCALE_MULT <= 0 else max(1, round(base_qty * SCALE_MULT))
    if qty == 0:
        msg = f'{symbol}: SCALE_MULT={SCALE_MULT} -- strategy scaled off, skipping entry (signal still logged).'
        log.info(msg)
        add_note(state, msg)
        return

    msg = (f'{symbol}: ENTRY SIGNAL side={state.breakout_side} right={right} '
           f'short={short_strike} long={long_strike} net_credit={net_credit:.2f} qty={qty}x '
           f'theoretical_credit=${net_credit*100*qty:.0f}')
    log.info(msg)
    add_note(state, msg)

    entry_event = {
        'event': 'entry', 'symbol': symbol, 'day': now_ny().strftime('%Y-%m-%d'),
        'side': state.breakout_side, 'right': right, 'short_strike': short_strike,
        'long_strike': long_strike, 'qty': qty, 'net_credit': net_credit,
        'theoretical_dollar': round(net_credit * 100 * qty, 2), 'dry_run': DRY_RUN,
    }

    if DRY_RUN:
        dmsg = (f'[DRY RUN] Would SELL {qty}x {symbol} {short_strike}/{long_strike} {right} vertical '
                f'@ {net_credit:.2f} credit. No order placed.')
        log.info(dmsg)
        add_note(state, dmsg)
        state.entered = True
        state.position = {'short_strike': short_strike, 'long_strike': long_strike, 'qty': qty,
                           'credit': net_credit, 'right': right, 'dry_run': True,
                           'short_contract': short_c, 'long_contract': long_c}
        record_trade_event(entry_event)
        return

    combo = Bag(symbol=short_c.symbol, exchange=short_c.exchange, currency='USD')
    combo.comboLegs = [
        ComboLeg(conId=short_c.conId, ratio=1, action='SELL', exchange=short_c.exchange),
        ComboLeg(conId=long_c.conId, ratio=1, action='BUY', exchange=long_c.exchange),
    ]
    # Combo parent order convention (fixed 2026-11-09 on trade_ic.py after the same rejection
    # there, confirmed working since via credit_spread/trade_ivp_BS.py): action is ALWAYS 'BUY'
    # for a combo order -- the ComboLegs above already carry the real SELL/BUY direction. The
    # price sign encodes credit vs debit: negative = paid (credit), positive = pay (debit). The
    # old 'SELL' + positive-price form triggers Error 201 ("riskless combination orders are not
    # allowed") -- it misrepresents a credit entry as a debit purchase to IBKR's risk engine.
    # This file was missed when that fix was applied elsewhere -- confirmed causing repeated
    # Error 201 rejections on every real breakout today (2026-11-10, both SPX and QQQ).
    order = LimitOrder('BUY', qty, round(-net_credit, 2))
    order.tif = 'DAY'   # explicit -- an unset TIF lets TWS's account-level order preset silently
                         # override it, which surfaces as Error 10349 and an outright cancel rather
                         # than a benign log line (same fix already applied to trade_ic.py 2026-11-24).
    order.orderRef = ORDER_REF
    trade = ib.placeOrder(combo, order)
    log.info(f'{symbol}: entry order submitted ({qty}x @ {net_credit:.2f} credit), waiting for fill...')
    fill_price = wait_fill(ib, trade)
    if fill_price is None:
        # Local status says not filled -- but this exact class of order has shown false
        # "Cancelled" reports before (Error 10349 TIF-preset notice) while actually filling on
        # IBKR's side (confirmed on trade_mom10.py/trade_ic.py, both fixed this way already;
        # this file was missed until caught live-monitoring on 2026-11-10: entered stayed False
        # across repeated retries after a real fill had already landed, risking a duplicate
        # position same as mom10's 2026-11-10 incident). Verify against the real executions
        # ledger before cancelling and retrying.
        ib.sleep(2)
        real = _check_real_combo_fill(ib, short_c, long_c)
        if real is not None:
            real_qty, real_credit = real
            log.warning(f'{symbol}: order status said not filled (local={trade.orderStatus.status}) but the '
                        f'broker execution ledger shows a real fill ({real_qty:.0f}x @ {real_credit:.2f} credit) -- '
                        f'using that, NOT submitting a duplicate order.')
            # The real fill checked above can be PARTIAL -- the original order may still have
            # quantity resting and working at the broker. Left alone, that remainder can fill
            # later with nothing here ever accounting for it (confirmed live on 2026-11-16: a
            # 3x SPX signal matched a 1x real fill here, state locked in qty=1, and the other
            # 2x filled later unmanaged -- never flattened, orphaned for the rest of the day).
            # Cancel whatever's left so the position can never grow past what we just recorded --
            # but cancelling doesn't take effect instantly, and the order's last resting lot(s)
            # can still complete in that gap (confirmed live on 2026-11-18: a 3x SPX signal
            # matched a 2x real fill here, cancelOrder fired, and the 3rd lot filled moments
            # later anyway -- state locked in qty=2 while the real broker position was 3x,
            # orphaning that last lot the same way the fix above was meant to prevent). Don't
            # trust the qty snapshot until the order itself reports nothing left resting --
            # wait for a genuinely terminal remaining=0 (filled or cancelled), then take one
            # final authoritative read of the real fill.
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
            recheck = _check_real_combo_fill(ib, short_c, long_c)
            if recheck is not None and recheck[0] > real_qty:
                log.warning(f'{symbol}: final check after cancel shows a bigger real fill than first seen '
                            f'({recheck[0]:.0f}x @ {recheck[1]:.2f} vs {real_qty:.0f}x @ {real_credit:.2f}) -- '
                            f'the cancel lost the race; using the larger confirmed quantity.')
                real_qty, real_credit = recheck
            state.entered = True
            state.position = {'short': short_c, 'long': long_c, 'short_strike': short_strike,
                               'long_strike': long_strike, 'qty': real_qty, 'credit': real_credit,
                               'right': right, 'combo': combo, 'trade': trade}
            record_trade_event({**entry_event, 'net_credit': real_credit, 'order_status': 'broker-verified-filled'})
            return
        log.error(f'{symbol}: entry order did not fill within {FILL_TIMEOUT_SECS}s '
                   f'(status={trade.orderStatus.status}); leaving unentered, will retry next poll.')
        try:
            ib.cancelOrder(order)
        except Exception:
            pass
        return

    # fill_price is the RAW combo avgFillPrice -- negative for a credit entry (the order itself
    # was placed at -net_credit, see the combo sign convention above). Every other place in this
    # file that stores a credit (the broker-recheck path just above, get_exit_cost(), the ledger)
    # uses the plain positive convention (credit received = positive number). Flip the sign here
    # too, or pos['credit'] silently stores a negative number and (pos['credit'] - exit_cost) in
    # check_exit() comes out roughly 2x too negative -- confirmed live 2026-11-25: a real +$90
    # winning trade (0.60 credit in, 0.30 debit to close) logged as a -$270 "loss" because this
    # exact line stored credit=-0.60 instead of +0.60.
    entry_credit = -fill_price
    log.info(f'{symbol}: ENTRY FILLED {qty}x {symbol} {short_strike}/{long_strike} {right} @ {entry_credit:.2f}')
    state.entered = True
    state.position = {'short': short_c, 'long': long_c, 'short_strike': short_strike,
                       'long_strike': long_strike, 'qty': qty, 'credit': entry_credit,
                       'right': right, 'combo': combo, 'trade': trade}
    record_trade_event({**entry_event, 'net_credit': entry_credit,
                         'order_status': str(trade.orderStatus.status) if trade else None})


def get_exit_cost(ib, symbol, pos, short_c, long_c):
    """Cost to close the spread (what it'd cost to buy back short + sell long),
    from whichever DATA_SOURCE is configured. Returns None if no usable price
    yet (caller should just retry next poll)."""
    if DATA_SOURCE == 'owl':
        expiry = now_ny().strftime('%Y%m%d')
        short_last = owl_last_price(symbol, expiry, pos['right'], pos['short_strike'])
        long_last = owl_last_price(symbol, expiry, pos['right'], pos['long_strike'])
        if short_last is None or long_last is None:
            msg = (f'{symbol}: exit -- OWL has no recent last-trade yet for '
                   f'{pos["short_strike"]}/{pos["long_strike"]} {pos["right"]}; will retry.')
            log.warning(msg)
            return None
        return short_last - long_last

    short_q = quote_mid(ib, short_c)
    long_q = quote_mid(ib, long_c)
    if short_q['ask'] is None or long_q['bid'] is None:
        return None
    return short_q['ask'] - long_q['bid']


def check_exit(ib, symbol, state: DayState):
    if not state.entered or state.closed or not state.position:
        return
    pos = state.position

    if DRY_RUN:
        # Reuse the contracts already qualified at entry -- re-qualifying from
        # scratch on every ~20s poll (as this used to do) hammers IBKR's
        # contract-qualification rate limit over a multi-hour hold and fails
        # silently, which is exactly what let a real signal sit unflattened
        # for hours with nothing in the log to show why.
        short_c = pos.get('short_contract')
        long_c = pos.get('long_contract')
        if short_c is None or long_c is None:
            # Fallback for a position entered before this field existed (e.g.
            # state from a still-running older process) -- build+qualify once
            # and cache it so we don't repeat this every poll either.
            trading_class = 'SPXW' if symbol == 'SPX' else 'QQQ'
            expiry = now_ny().strftime('%Y%m%d')
            short_c = build_option(symbol, trading_class, expiry, pos['short_strike'], pos['right'])
            long_c = build_option(symbol, trading_class, expiry, pos['long_strike'], pos['right'])
            try:
                ib.qualifyContracts(short_c, long_c)
            except Exception as e:
                log.warning(f'{symbol}: dry-run exit quote qualify failed ({e}); will retry next poll.')
                return
            pos['short_contract'] = short_c
            pos['long_contract'] = long_c

        cost_to_close = get_exit_cost(ib, symbol, pos, short_c, long_c)
        if cost_to_close is None:
            return
        flatten, reason = _flatten_check(cost_to_close)
        if not flatten:
            return
        pnl_gross = round((pos['credit'] - cost_to_close) * 100 * pos['qty'], 2)
        commission = round(estimate_commission(symbol, pos['qty']), 2)
        pnl_dollar = round(pnl_gross - commission, 2)
        dmsg = (f'[DRY RUN] Would BUY BACK {pos["qty"]}x {symbol} {pos["short_strike"]}/{pos["long_strike"]} '
                f'{pos["right"]} vertical @ {cost_to_close:.3f} ({reason}). Est. P&L ${pnl_dollar:+.0f} net of '
                f'est. ${commission:.0f} commission (${pnl_gross:+.0f} gross). No order placed.')
        log.info(dmsg)
        add_note(state, dmsg)
        state.closed = True
        record_trade_event({
            'event': 'exit', 'symbol': symbol, 'day': now_ny().strftime('%Y-%m-%d'),
            'reason': reason, 'cost_to_close': round(cost_to_close, 3),
            'pnl_dollar': pnl_dollar, 'pnl_dollar_gross': pnl_gross, 'commission': commission,
            'dry_run': True,
        })
        return

    cost_to_close = get_exit_cost(ib, symbol, pos, pos['short'], pos['long'])
    if cost_to_close is None:
        return
    flatten, reason = _flatten_check(cost_to_close)

    # A previous flatten attempt may still be genuinely live (not yet filled, not actually
    # cancelled -- just unconfirmed, same Error 10349 artifact documented elsewhere in this
    # file). Don't submit a second flatten order on top of it.
    prior = pos.get('exit_trade')
    if prior is not None:
        if prior.orderStatus.status == 'Filled':
            _finalize_fade_exit(symbol, state, pos, cost_to_close, pos.get('exit_reason', reason),
                                 prior.orderStatus.avgFillPrice, confirmed=True)
            return
        if _combo_is_flat(ib, pos['short'], pos['long']):
            _finalize_fade_exit(symbol, state, pos, cost_to_close, pos.get('exit_reason', reason),
                                 cost_to_close, confirmed=False)
            return
        if prior.orderStatus.status not in ('Cancelled', 'ApiCancelled', 'Inactive'):
            submitted_at = pos.get('exit_submitted_at')
            stale = submitted_at is not None and (now_ny() - submitted_at).total_seconds() > STALE_FLATTEN_SECS
            if stale and cost_to_close <= ZERO_OUT_THRESH:
                # A MarketOrder resting this long on an already-worthless spread almost
                # certainly has no counterparty to trade against (zero liquidity, not a broker
                # glitch) -- confirmed live 2026-11-16: QQQ's zeroed-out flatten sat 'Submitted'
                # for hours before IBKR auto-cancelled it as an expired DAY order, during which
                # check_exit never got anything but this same "still live" branch, so the
                # position never got a ledger record despite the outcome already being safe
                # and known. Give up on this one order and record the exit at the current
                # (near-zero) cost rather than leaving it in limbo for the rest of the day --
                # still re-checks real position state next poll if this read is somehow wrong.
                try:
                    ib.cancelOrder(prior.order)
                except Exception:
                    pass
                add_note(state, f'{symbol}: flatten order stale ({(now_ny()-submitted_at).total_seconds():.0f}s, '
                                 f'status={prior.orderStatus.status}) with cost_to_close still ~0 -- giving up on '
                                 f'this order and recording the exit at current cost rather than waiting further.')
                _finalize_fade_exit(symbol, state, pos, cost_to_close, pos.get('exit_reason', reason),
                                     cost_to_close, confirmed=False)
                return
            add_note(state, f'{symbol}: previous flatten order still live (status={prior.orderStatus.status}); '
                             f'not submitting a duplicate, will re-check next poll.')
            return
        # prior order is genuinely terminal and broker still shows the position open --
        # safe to submit a fresh flatten order below.

    if flatten:
        combo = Bag(symbol=pos['short'].symbol, exchange=pos['short'].exchange, currency='USD')
        combo.comboLegs = [
            ComboLeg(conId=pos['short'].conId, ratio=1, action='BUY', exchange=pos['short'].exchange),
            ComboLeg(conId=pos['long'].conId, ratio=1, action='SELL', exchange=pos['long'].exchange),
        ]
        order = MarketOrder('BUY', pos['qty'])
        order.tif = 'DAY'   # see entry order above -- same Error-10349 exposure on an unset TIF
        order.orderRef = ORDER_REF
        trade = ib.placeOrder(combo, order)
        pos['exit_trade'] = trade
        pos['exit_reason'] = reason
        pos['exit_submitted_at'] = now_ny()
        log.info(f'{symbol}: FLATTEN ({reason}) order submitted: {trade}')
        # Deliberately NOT setting state.closed=True here -- see the identical fix and
        # explanation on trade_ic.py's check_exit (2026-11-09), now also needed here: a
        # resting MarketOrder reported 'Cancelled' by Error 10349 can still actually fill, or
        # just still be genuinely resting ('Submitted'), well after we'd otherwise have walked
        # away believing the position closed. Confirmed live on 2026-11-10: QQQ's 15x flatten
        # hit exactly this (local status flipped Cancelled->Submitted at 10:46:56, order still
        # resting, position still open) right after this bug was found on the entry side.
        fill_price = wait_fill(ib, trade)
        if fill_price is not None:
            _finalize_fade_exit(symbol, state, pos, cost_to_close, reason, fill_price, confirmed=True)
            return
        ib.sleep(3)
        if _combo_is_flat(ib, pos['short'], pos['long']):
            _finalize_fade_exit(symbol, state, pos, cost_to_close, reason, cost_to_close, confirmed=False)
            return
        log.warning(f'{symbol}: flatten order not confirmed (status={trade.orderStatus.status}) and broker '
                    f'position is still open -- NOT marking closed; will retry next poll.')
        add_note(state, f'Flatten order unconfirmed (status={trade.orderStatus.status}); will retry.')


def _combo_is_flat(ib, short_c, long_c):
    """True if both legs of this credit vertical now show zero position on the broker -- the
    only reliable way to tell a genuinely-cancelled flatten order from one whose local status
    lied (see the Error 10349 note at this function's call sites)."""
    conids = {short_c.conId, long_c.conId}
    held = {p.contract.conId for p in ib.positions() if p.position != 0}
    return conids.isdisjoint(held)


def _finalize_fade_exit(symbol, state, pos, cost_to_close, reason, exit_cost, confirmed):
    pnl_gross = round((pos['credit'] - exit_cost) * 100 * pos['qty'], 2)
    commission = round(estimate_commission(symbol, pos['qty']), 2)
    pnl_dollar = round(pnl_gross - commission, 2)
    state.closed = True
    tag = 'EXIT FILLED' if confirmed else 'exit filled (unconfirmed price, broker-verified flat)'
    log.info(f'{symbol}: {tag} @ {exit_cost:.3f}. P&L=${pnl_dollar:+.0f} net of est. ${commission:.0f} '
             f'commission (${pnl_gross:+.0f} gross; entry credit {pos["credit"]:.2f}).')
    add_note(state, f'{tag} @ {exit_cost:.3f}, pnl=${pnl_dollar:+.0f} net (${pnl_gross:+.0f} gross)')
    record_trade_event({
        'event': 'exit', 'symbol': symbol, 'day': now_ny().strftime('%Y-%m-%d'),
        'reason': reason, 'cost_to_close': round(cost_to_close, 3),
        'pnl_dollar': pnl_dollar, 'pnl_dollar_gross': pnl_gross, 'commission': commission,
        'dry_run': False, 'order_status': 'filled' if confirmed else 'broker-verified-flat',
    })


def _flatten_check(cost_to_close):
    if cost_to_close <= ZERO_OUT_THRESH:
        return True, f'zeroed out (cost_to_close={cost_to_close:.3f})'
    if now_ny().time() >= EOD_FLATTEN_TIME:
        return True, 'EOD flatten window'
    return False, None


def serialize_state(sym, st: DayState):
    pos = None
    if st.position:
        pos = {
            'short_strike': st.position.get('short_strike') or getattr(st.position.get('short'), 'strike', None),
            'long_strike': st.position.get('long_strike') or getattr(st.position.get('long'), 'strike', None),
            'right': st.position.get('right'),
            'qty': st.position.get('qty'),
            'credit': st.position.get('credit'),
            'theoretical_dollar': (st.position.get('credit') or 0) * 100 * (st.position.get('qty') or 0),
        }
    return {
        'symbol': sym,
        'range_hi': st.range_hi,
        'range_lo': st.range_lo,
        'range_ready': st.range_ready,
        'last_underlying': st.last_underlying,
        'breakout_side': st.breakout_side,
        'breakout_time': st.breakout_time.strftime('%H:%M') if st.breakout_time else None,
        'day_skipped': st.day_skipped,
        'day_resolved': st.day_resolved,
        'entered': st.entered,
        'closed': st.closed,
        'position': pos,
        'last_quote_note': st.last_quote_note,
        'notes': st.notes,
    }


def write_status(connected, account, states, extra_note=None):
    payload = {
        'updated_at': now_ny().strftime('%Y-%m-%d %H:%M:%S ET'),
        'connected': connected,
        'dry_run': DRY_RUN,
        'account': account,
        'note': extra_note,
        'symbols': {sym: serialize_state(sym, st) for sym, st in states.items()},
    }
    tmp = STATUS_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(STATUS_FILE)


def log_tz_sanity_check():
    t = now_ny()
    offset = t.utcoffset()
    abbr = t.tzname()  # 'EST' or 'EDT'
    hours = offset.total_seconds() / 3600
    log.info(f'Timezone sanity check: America/New_York now reports {t.strftime("%Y-%m-%d %H:%M:%S")} '
             f'{abbr} (UTC{hours:+.0f}). Expect EST/UTC-5 roughly Nov-Mar, EDT/UTC-4 roughly Mar-Nov -- '
             f'if that looks wrong for today\'s date, the system\'s tzdata package is stale.')


def check_owl_token():
    """Fail fast at startup if OWL is configured but the token is missing/
    expired, rather than discovering it mid-session via silent quote gaps."""
    if not OWL_TOKEN_FILE.exists():
        raise SystemExit(f'DATA_SOURCE=owl but {OWL_TOKEN_FILE} does not exist.')
    try:
        owl_get_bars('SPY', period='1d', limit=1)
    except urllib.error.HTTPError as e:
        raise SystemExit(f'DATA_SOURCE=owl but the token looks invalid/expired: HTTP {e.code} {e.reason}. '
                          f'Get a fresh JWT from the OWL /developer page and replace {OWL_TOKEN_FILE}.')
    log.info('OWL token check passed.')


def main():
    log.info(f'Starting trade_fade bot. TRADING_MODE={TRADING_MODE}  PORT={PORT}  DRY_RUN={DRY_RUN}  '
             f'DATA_SOURCE={DATA_SOURCE}  SCALE_MULT={SCALE_MULT}')
    log_tz_sanity_check()
    if DATA_SOURCE == 'owl':
        check_owl_token()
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
                        ib = connect()
                        account = ib.managedAccounts()[0] if ib.managedAccounts() else None
                        underlyings = {sym: underlying_contract(ib, sym) for sym in SYMBOLS}
                        write_status(True, account, states, extra_note='Connected.')
                    except Exception as e:
                        log.error(f'Connection failed: {e}; retrying in {RECONNECT_WAIT_SECS}s.')
                        write_status(False, None, states, extra_note=f'Connection failed: {e}; retrying...')
                        pytime.sleep(RECONNECT_WAIT_SECS)
                        continue

                # --- new trading day: reset per-symbol state so yesterday's range/breakout don't carry over ---
                if current_trading_day != t.date():
                    if current_trading_day is not None:
                        log.info(f'New trading day ({t.date()}); resetting state for {", ".join(SYMBOLS)}.')
                    states = {sym: DayState() for sym in SYMBOLS}
                    current_trading_day = t.date()
                    reconciled_today = False

                # --- pick up any combo already open in the account that this process (a fresh
                # restart) has no in-memory record of yet ---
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

                for sym, contract in underlyings.items():
                    st = states[sym]
                    if st.closed or st.day_skipped:
                        continue
                    try:
                        bars = fetch_today_bars_owl(sym) if DATA_SOURCE == 'owl' else fetch_today_bars(ib, contract)
                        update_range_and_breakout(st, bars)
                        try_enter(ib, sym, st)
                        check_exit(ib, sym, st)
                        write_status(True, account, states)
                    except Exception as e:
                        # Anything here used to be uncaught -- a single transient failure (an OWL
                        # HTTP timeout/hiccup, a flaky IBKR call, etc.) would crash the whole process
                        # silently, since stderr is discarded under nohup and nothing here was ever
                        # logged. Log it and move on to the next symbol/poll instead of dying.
                        log.error(f'{sym}: unhandled error in poll loop ({type(e).__name__}: {e}); continuing.')
                        add_note(st, f'ERROR: {type(e).__name__}: {e}')

                ib.sleep(POLL_SECS)
            except Exception as e:
                # Outer safety net: anything NOT already caught above (e.g. in the day-reset or
                # market-hours bookkeeping, not just the per-symbol block) used to crash the whole
                # process silently under nohup. Log it, back off briefly, and keep the loop alive
                # rather than die -- KeyboardInterrupt/SystemExit still propagate past this (they
                # aren't Exception subclasses), so Ctrl+C and the deliberate safety aborts still work.
                log.error(f'Unhandled error in main loop ({type(e).__name__}: {e}); continuing after {RECONNECT_WAIT_SECS}s.')
                pytime.sleep(RECONNECT_WAIT_SECS)
    except KeyboardInterrupt:
        log.info('Interrupted by user.')
        write_status(True, account, states, extra_note='Stopped by user.')
    finally:
        if ib is not None and ib.isConnected():
            ib.disconnect()
        log.info('Disconnected.')


if __name__ == '__main__':
    main()
