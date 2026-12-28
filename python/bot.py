#!/usr/bin/env python3
"""Muara Defined Risk: a long-premium options bot for predicted.gg.

Design in one paragraph: the score for this race is MPPM at gamma 10, which
punishes variance hard, so this bot never sells naked options and never
concentrates.  It buys a small ladder of near-the-money calls and puts on
Deribit BTC/ETH (USDC-settled) across two expiry buckets, tilting the
call/put mix with a simple multi-day momentum reading, and it buys exactly
one US listed SPY/QQQ contract during a NYSE session so the scoring window
is signed on the NYSE trading-day grid.  Every position is long premium, so
the worst case per contract is the premium paid; total open premium is
capped at a small slice of equity.  Positions are sold back on a large gain,
a large loss, or when expiry gets close.

The bot is tick-based and idempotent: each run re-reads the account,
positions and orders from predicted.gg, reconciles them with its own state
file, and only then decides.  It places market orders only, tags every order
``mf1.<commit8>.<n>`` with a monotone counter, retries read-only GETs, and
never retries an order POST (a timed-out POST may already have filled).

Pure standard library.  The predicted.gg key comes from the environment
variable PREDICTED_API_KEY and is never printed.  Deribit quotes come from
Deribit's public API, which needs no key.
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PREDICTED_BASE = "https://api.predicted.gg"
DERIBIT_BASE = "https://www.deribit.com/api/v2/public"
USER_AGENT = "MuaraDefinedRisk/1.0 (make.fun predicted-options-all-week-01)"

# Race window (UTC).  Orders before the open would be pre-window fills and
# orders after the deadline cannot count, so both are refused outright.
WINDOW_OPEN = datetime(2026, 12, 27, 18, 38, tzinfo=timezone.utc)
WINDOW_CLOSE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
# On the final UTC day fresh premium mostly buys spread and theta; only
# enter then if the minimum-fill gate still needs help.
FINAL_DAY_START = datetime(2027, 1, 4, 0, 0, tzinfo=timezone.utc)

# --- Risk budget -----------------------------------------------------------
# Gamma 10 makes variance expensive, so the whole book risks a twentieth of
# equity in premium at most, spread over about ten contracts.
TOTAL_PREMIUM_CAP = 0.06        # open premium <= 6% of equity
PER_POSITION_CAP = 0.015        # one contract's premium <= 1.5% of equity
TARGET_DERIBIT_POSITIONS = 10   # five BTC + five ETH, calls and puts mixed
MAX_NEW_PER_TICK = 4            # stagger entries across ticks
MAX_NEW_PER_TICK_URGENT = 8     # when the fill gate is at risk near the end
MIN_FILLS_WANTED = 12           # a little headroom over the gate of 10

# --- Contract selection ----------------------------------------------------
MIN_DAYS_TO_EXPIRY = 7          # avoid the steepest theta decay
MAX_DAYS_TO_EXPIRY = 32         # roughly one to four weeks out
EXIT_DAYS_TO_EXPIRY = 2         # sell back before expiry week gamma/theta
MAX_SPREAD_FRACTION = 0.08      # venue refuses >10% of mid; stay clear
CALL_MONEYNESS = (0.96, 1.08)   # strike/spot band for calls
PUT_MONEYNESS = (0.92, 1.04)    # strike/spot band for puts
# Ladder targets per slot within one (underlying, type) group: strike offset
# from spot and preferred days to expiry.  Alternating expiry buckets keeps
# the book from sharing a single expiry cliff.
CALL_LADDER = [(0.000, 14), (0.020, 24), (-0.015, 10), (0.040, 28)]
PUT_LADDER = [(0.000, 14), (-0.020, 24), (0.015, 10), (-0.040, 28)]

# --- Exits -----------------------------------------------------------------
TAKE_PROFIT = 0.80              # sell when the bid is +80% over entry
STOP_LOSS = -0.60               # sell when the bid is -60% under entry
REENTRY_COOLDOWN_HOURS = 12     # do not immediately rebuy an exited contract

# --- US listed leg ---------------------------------------------------------
US_UNDERLYINGS = ("SPY", "QQQ")
US_MIN_DAYS_TO_EXPIRY = 7
US_MAX_DAYS_TO_EXPIRY = 21
US_PREFERRED_DAYS = 12
US_MIN_EQUITY = 5000.0          # one ATM contract must stay a small slice
US_MIN_CASH = 1200.0

DERIBIT_UNDERLYINGS = ("BTC-USD", "ETH-USD")
DEFAULT_MIN_QTY = {"BTC": 0.01, "ETH": 0.1}
DEFAULT_QTY_STEP = {"BTC": 0.01, "ETH": 0.1}

OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")
DERIBIT_RE = re.compile(
    r"^(BTC|ETH)_USDC-(\d{1,2}[A-Z]{3}\d{2})-([0-9]+(?:d[0-9]+)?)-([CP])$"
)
MONTHS = {name: i + 1 for i, name in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}

NYSE_HOLIDAYS = {
    "2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15",
    "2027-04-02", "2027-05-31", "2027-06-18", "2027-07-05",
    "2027-09-06", "2027-11-25", "2027-12-24",
}


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("%s %s" % (stamp, message), flush=True)


def to_float(value, default=None):
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def first_present(row, names):
    for name in names:
        if isinstance(row, dict) and row.get(name) not in (None, ""):
            return row[name]
    return None


def extract_items(payload):
    """Pull the row list out of the several shapes APIs like to return."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "list", "instruments", "positions", "orders",
                    "data", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                nested = extract_items(value)
                if nested:
                    return nested
    return []


# ---------------------------------------------------------------------------
# HTTP helpers.  GETs may retry transient failures; POSTs never do.
# ---------------------------------------------------------------------------

def http_json(url, api_key=None, payload=None, timeout=25):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    data = None
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace") if error.fp else ""
        raise RuntimeError(
            "HTTP %d from %s: %s"
            % (error.code, urllib.parse.urlsplit(url).path, body[:300])
        ) from None
    if not body.strip():
        return {}
    return json.loads(body)


def get_json_with_retry(url, api_key=None, attempts=3):
    last_error = None
    for attempt in range(attempts):
        try:
            return http_json(url, api_key=api_key)
        except (RuntimeError, urllib.error.URLError, TimeoutError,
                json.JSONDecodeError) as error:
            last_error = error
            # A 4xx other than 429 will not heal by asking again.
            text = str(error)
            if text.startswith("HTTP 4") and not text.startswith("HTTP 429"):
                raise
            if attempt + 1 < attempts:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("GET failed after %d attempts: %s" % (attempts, last_error))


# ---------------------------------------------------------------------------
# predicted.gg reads
# ---------------------------------------------------------------------------

def fetch_account(api_key):
    payload = get_json_with_retry(PREDICTED_BASE + "/v1/account", api_key)
    account = payload.get("account", payload) if isinstance(payload, dict) else {}
    equity = to_float(first_present(account, ("equity", "total_equity", "balance")))
    cash = to_float(first_present(account, ("cash", "cash_balance", "available_cash")))
    buying_power = to_float(
        first_present(account, ("buying_power", "buyingPower")), cash)
    if equity is None:
        equity = cash
    return {"equity": equity, "cash": cash, "buying_power": buying_power,
            "currency": account.get("currency") if isinstance(account, dict) else None}


def fetch_positions(api_key):
    payload = get_json_with_retry(PREDICTED_BASE + "/v1/positions", api_key)
    positions = []
    for row in extract_items(payload):
        if not isinstance(row, dict):
            continue
        symbol = first_present(row, ("symbol", "instrument", "instrument_symbol"))
        if not symbol:
            continue
        qty = to_float(first_present(row, ("qty", "quantity", "position", "size")), 0.0)
        side = str(first_present(row, ("side", "direction")) or "").lower()
        if side in ("short", "sell") and qty > 0:
            qty = -qty
        positions.append({
            "symbol": str(symbol),
            "qty": qty,
            "qty_raw": first_present(row, ("qty", "quantity", "position", "size")),
            "avg_price": to_float(first_present(
                row, ("avg_price", "average_price", "entry_price",
                      "avg_entry_price", "cost_price"))),
            "venue": str(first_present(row, ("venue", "exchange")) or ""),
            "asset_class": str(first_present(row, ("asset_class", "class")) or ""),
            "multiplier": to_float(first_present(row, ("multiplier",)), 1.0),
        })
    return [p for p in positions if p["qty"] != 0]


def fetch_orders(api_key):
    payload = get_json_with_retry(PREDICTED_BASE + "/v1/orders", api_key)
    orders = []
    for row in extract_items(payload):
        if not isinstance(row, dict):
            continue
        symbol = first_present(row, ("symbol", "instrument", "instrument_symbol"))
        if not symbol:
            continue
        orders.append({
            "symbol": str(symbol),
            "side": str(first_present(row, ("side",)) or "").lower(),
            "status": str(first_present(row, ("status", "state")) or "").lower(),
            "filled_qty": to_float(first_present(
                row, ("filled_qty", "filled_quantity", "fill_qty")), 0.0),
            "venue": str(first_present(row, ("venue", "exchange")) or ""),
            "client_order_id": str(first_present(
                row, ("client_order_id", "clientOrderId")) or ""),
        })
    return orders


def order_is_filled(order):
    if order["filled_qty"] and order["filled_qty"] > 0:
        return True
    return order["status"] in ("filled", "fill", "complete", "completed",
                                "executed", "closed")


def fetch_catalog(api_key, underlying, max_pages=25):
    """All option instruments predicted.gg lists for one underlying."""
    catalog = {}
    cursor = None
    for _ in range(max_pages):
        params = {"asset_class": "option", "underlying": underlying}
        if cursor:
            params["cursor"] = cursor
        url = PREDICTED_BASE + "/v1/instruments?" + urllib.parse.urlencode(params)
        payload = get_json_with_retry(url, api_key)
        rows = extract_items(payload)
        for row in rows:
            if isinstance(row, dict) and row.get("symbol"):
                catalog[str(row["symbol"])] = row
        cursor = None
        if isinstance(payload, dict):
            cursor = first_present(
                payload, ("next_cursor", "nextCursor", "cursor"))
            if isinstance(payload.get("pagination"), dict):
                cursor = cursor or first_present(
                    payload["pagination"], ("next_cursor", "nextCursor"))
        if not cursor or not rows:
            break
    return catalog


# ---------------------------------------------------------------------------
# Symbol parsing
# ---------------------------------------------------------------------------

def parse_deribit_symbol(symbol):
    match = DERIBIT_RE.match(symbol or "")
    if not match:
        return None
    coin, expiry_text, strike_text, kind = match.groups()
    day = int(expiry_text[:-5])
    month = MONTHS.get(expiry_text[-5:-2])
    year = 2000 + int(expiry_text[-2:])
    if not month:
        return None
    # Deribit options expire at 08:00 UTC on the named date.
    expiry = datetime(year, month, day, 8, 0, tzinfo=timezone.utc)
    strike = float(strike_text.replace("d", "."))
    return {"coin": coin, "expiry": expiry, "strike": strike,
            "option_type": "call" if kind == "C" else "put"}


def parse_occ_symbol(symbol):
    match = OCC_RE.match(symbol or "")
    if not match:
        return None
    underlying, date_text, kind, strike_text = match.groups()
    expiry = datetime(2000 + int(date_text[0:2]), int(date_text[2:4]),
                      int(date_text[4:6]), tzinfo=timezone.utc)
    return {"underlying": underlying, "expiry": expiry,
            "strike": int(strike_text) / 1000.0,
            "option_type": "call" if kind == "C" else "put"}


def instrument_expiry(row, symbol):
    """Expiry from the catalog row when present, else from the symbol."""
    raw = first_present(row, ("expiration", "expiry", "expiration_date",
                              "expires_at", "expiry_date"))
    if isinstance(raw, (int, float)) and raw > 0:
        seconds = raw / 1000.0 if raw > 10_000_000_000 else float(raw)
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    if isinstance(raw, str) and raw:
        text = raw.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    parsed = parse_deribit_symbol(symbol) or parse_occ_symbol(symbol)
    return parsed["expiry"] if parsed else None


def instrument_flag(row, names):
    value = first_present(row, names)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ("true", "yes", "1")
    return None


# ---------------------------------------------------------------------------
# Deribit public quotes and momentum
#
# Units matter here.  Deribit's classic BTC/ETH option book is denominated
# in the coin itself (a premium of 0.05 means 0.05 BTC), while the USDC book
# that predicted.gg mirrors is denominated in USDC per coin (a premium of
# 2400 means $2,400 for one coin of cover).  This bot reads the USDC book
# first, so premiums arrive already in dollars; the classic book is only a
# fallback and is converted explicitly, premium_usd = premium_coin * spot.
# Either way every quote is sanity-checked against intrinsic value before
# it can become an order, so a unit mix-up cannot silently size a trade.
# ---------------------------------------------------------------------------

def _book_summary(currency):
    url = (DERIBIT_BASE + "/get_book_summary_by_currency?"
           + urllib.parse.urlencode({"currency": currency, "kind": "option"}))
    payload = get_json_with_retry(url)
    return extract_items(payload)


def fetch_deribit_quotes():
    """Return {predicted_symbol: quote} with premiums in USD per coin."""
    quotes = {}
    try:
        for row in _book_summary("USDC"):
            name = str(row.get("instrument_name") or "")
            if not (name.startswith("BTC_USDC-") or name.startswith("ETH_USDC-")):
                continue
            quotes[name] = {
                "bid": to_float(row.get("bid_price")),
                "ask": to_float(row.get("ask_price")),
                "mark": to_float(row.get("mark_price")),
                "underlying_price": to_float(row.get("underlying_price")),
                "open_interest": to_float(row.get("open_interest"), 0.0),
                "volume": to_float(row.get("volume"), 0.0),
                "source": "deribit-usdc-book",
            }
    except RuntimeError as error:
        log("Deribit USDC book unavailable (%s); trying classic book" % error)
    if quotes:
        return quotes
    # Fallback: classic coin-denominated book, converted at the row's own
    # underlying price.  BTC-29JAN27-50000-C becomes BTC_USDC-29JAN27-50000-C.
    for coin in ("BTC", "ETH"):
        for row in _book_summary(coin):
            name = str(row.get("instrument_name") or "")
            parts = name.split("-")
            if len(parts) != 4 or parts[0] != coin:
                continue
            spot = to_float(row.get("underlying_price"))
            if not spot or spot <= 0:
                continue
            symbol = "%s_USDC-%s-%s-%s" % (coin, parts[1], parts[2], parts[3])

            def convert(value):
                number = to_float(value)
                return number * spot if number is not None else None

            quotes[symbol] = {
                "bid": convert(row.get("bid_price")),
                "ask": convert(row.get("ask_price")),
                "mark": convert(row.get("mark_price")),
                "underlying_price": spot,
                "open_interest": to_float(row.get("open_interest"), 0.0),
                "volume": to_float(row.get("volume"), 0.0),
                "source": "deribit-classic-book-converted",
            }
    return quotes


def fetch_momentum(coin):
    """Multi-day rate of change of the perpetual, as a signed fraction."""
    now_ms = int(time.time() * 1000)
    params = {
        "instrument_name": coin + "-PERPETUAL",
        "start_timestamp": now_ms - 12 * 86400 * 1000,
        "end_timestamp": now_ms,
        "resolution": "1D",
    }
    url = DERIBIT_BASE + "/get_tradingview_chart_data?" + urllib.parse.urlencode(params)
    try:
        payload = get_json_with_retry(url)
    except RuntimeError as error:
        log("momentum for %s unavailable (%s); assuming flat" % (coin, error))
        return 0.0
    closes = []
    result = payload.get("result") if isinstance(payload, dict) else None
    if isinstance(result, dict):
        closes = [c for c in result.get("close", []) if isinstance(c, (int, float))]
    if len(closes) < 3 or closes[-1] <= 0:
        return 0.0
    roc_fast = closes[-1] / closes[-3] - 1.0
    roc_slow = closes[-1] / closes[-6] - 1.0 if len(closes) >= 6 else roc_fast
    return 0.4 * roc_fast + 0.6 * roc_slow


def intrinsic_value(option_type, spot, strike):
    if option_type == "call":
        return max(0.0, spot - strike)
    return max(0.0, strike - spot)


def quote_is_sane(option_type, spot, strike, bid, ask):
    """Reject premiums that cannot be dollars-per-coin for this contract."""
    if spot is None or spot <= 0 or strike <= 0:
        return False
    if bid is None or ask is None or bid <= 0 or ask <= bid:
        return False
    intrinsic = intrinsic_value(option_type, spot, strike)
    # A buy must not price below intrinsic value (that would mean the unit
    # conversion is wrong), and time value beyond 30% of spot for a contract
    # a few weeks out is not credible either.
    if ask < intrinsic * 0.98:
        return False
    if ask > intrinsic + 0.30 * spot:
        return False
    if ask > 0.25 * spot and intrinsic < 0.10 * spot:
        return False
    mid = 0.5 * (bid + ask)
    if mid <= 0 or (ask - bid) / mid > MAX_SPREAD_FRACTION:
        return False
    return True


def build_candidates(catalog, quotes, now):
    """Tradable, sane, near-the-money Deribit contracts worth considering."""
    candidates = []
    for symbol, quote in quotes.items():
        parsed = parse_deribit_symbol(symbol)
        if not parsed:
            continue
        row = catalog.get(symbol)
        if row is None:
            continue  # predicted.gg does not list it; never guess a symbol
        if instrument_flag(row, ("tradable",)) is False:
            continue
        if instrument_flag(row, ("close_only", "closeOnly")) is True:
            continue
        expiry = instrument_expiry(row, symbol) or parsed["expiry"]
        days = (expiry - now).total_seconds() / 86400.0
        if days < MIN_DAYS_TO_EXPIRY or days > MAX_DAYS_TO_EXPIRY:
            continue
        spot = quote.get("underlying_price")
        strike = to_float(first_present(row, ("strike", "strike_price")),
                          parsed["strike"])
        option_type = str(first_present(
            row, ("option_type", "type")) or parsed["option_type"]).lower()
        if option_type not in ("call", "put"):
            option_type = parsed["option_type"]
        if not quote_is_sane(option_type, spot, strike,
                             quote.get("bid"), quote.get("ask")):
            continue
        moneyness = strike / spot
        band = CALL_MONEYNESS if option_type == "call" else PUT_MONEYNESS
        if moneyness < band[0] or moneyness > band[1]:
            continue
        mid = 0.5 * (quote["bid"] + quote["ask"])
        candidates.append({
            "symbol": symbol,
            "coin": parsed["coin"],
            "option_type": option_type,
            "strike": strike,
            "spot": spot,
            "expiry": expiry,
            "days": days,
            "bid": quote["bid"],
            "ask": quote["ask"],
            "mark": quote.get("mark"),
            "spread_fraction": (quote["ask"] - quote["bid"]) / mid,
            "open_interest": quote.get("open_interest") or 0.0,
            "volume": quote.get("volume") or 0.0,
            "min_qty": to_float(first_present(row, ("min_qty", "min_quantity")),
                                DEFAULT_MIN_QTY[parsed["coin"]]),
            "qty_step": to_float(first_present(
                row, ("qty_increment", "qty_step", "quantity_increment")),
                DEFAULT_QTY_STEP[parsed["coin"]]),
            "venue": str(first_present(row, ("venue",)) or "DERIBIT"),
        })
    return candidates


def pick_candidate(candidates, coin, option_type, slot_index, held_symbols,
                   held_expiries, cooled_down):
    """Best contract for one ladder slot, favouring strike/expiry diversity."""
    ladder = CALL_LADDER if option_type == "call" else PUT_LADDER
    offset, preferred_days = ladder[min(slot_index, len(ladder) - 1)]
    best = None
    best_score = None
    for cand in candidates:
        if cand["coin"] != coin or cand["option_type"] != option_type:
            continue
        if cand["symbol"] in held_symbols or cand["symbol"] in cooled_down:
            continue
        strike_error = abs(math.log(cand["strike"] / cand["spot"]) - offset)
        expiry_error = abs(cand["days"] - preferred_days) / 30.0
        spread_penalty = max(0.0, cand["spread_fraction"] - 0.03) * 2.0
        liquidity_bonus = min(0.05, math.log1p(cand["open_interest"]) / 200.0)
        same_expiry_penalty = 0.06 if cand["expiry"].date() in held_expiries else 0.0
        score = (strike_error * 3.0 + expiry_error + spread_penalty
                 + same_expiry_penalty - liquidity_bonus)
        if best_score is None or score < best_score:
            best, best_score = cand, score
    return best


# ---------------------------------------------------------------------------
# NYSE session and the US listed leg
# ---------------------------------------------------------------------------

def nyse_session(now):
    """(is_open, new_york_date) for the regular session, with a small buffer
    at both ends where option spreads are usually widest."""
    local = now.astimezone(ZoneInfo("America/New_York"))
    if local.weekday() >= 5:
        return False, local.date()
    if local.strftime("%Y-%m-%d") in NYSE_HOLIDAYS:
        return False, local.date()
    minutes = local.hour * 60 + local.minute
    return (9 * 60 + 35) <= minutes < (15 * 60 + 55), local.date()


def pick_us_contract(catalogs, now, prefer_put):
    """One SPY/QQQ contract near the money, expiry about two weeks out.

    predicted.gg serves no quotes and there is no dependable free US option
    quote feed, so the premium of this single contract cannot be verified
    before the order.  That is exactly why it is one contract and why its
    job is the NYSE-grid requirement plus a little equity diversification,
    not a sized bet.  Spot is taken from the catalog row if the venue ever
    publishes it; otherwise the median listed strike of the chosen expiry
    stands in for spot, since chains are listed around the underlying.
    """
    wanted_type = "put" if prefer_put else "call"
    for underlying in US_UNDERLYINGS:
        catalog = catalogs.get(underlying) or {}
        rows = []
        for symbol, row in catalog.items():
            parsed = parse_occ_symbol(symbol)
            if not parsed or parsed["underlying"] != underlying:
                continue
            if instrument_flag(row, ("tradable",)) is False:
                continue
            if instrument_flag(row, ("close_only", "closeOnly")) is True:
                continue
            expiry = instrument_expiry(row, symbol) or parsed["expiry"]
            days = (expiry - now).total_seconds() / 86400.0
            if days < US_MIN_DAYS_TO_EXPIRY or days > US_MAX_DAYS_TO_EXPIRY:
                continue
            strike = to_float(first_present(row, ("strike", "strike_price")),
                              parsed["strike"])
            spot_hint = to_float(first_present(
                row, ("underlying_price", "underlying_last", "spot",
                      "last_price", "underlying")))
            rows.append({"symbol": symbol, "expiry": expiry, "days": days,
                         "strike": strike, "option_type": parsed["option_type"],
                         "spot_hint": spot_hint,
                         "venue": str(first_present(row, ("venue",)) or "ALPACA_OPRA")})
        if not rows:
            continue
        # Choose the expiry closest to the preferred tenor that actually
        # lists the wanted type.
        expiries = sorted({r["expiry"].date() for r in rows
                           if r["option_type"] == wanted_type},
                          key=lambda d: abs((d - now.date()).days
                                            - US_PREFERRED_DAYS))
        for expiry_date in expiries:
            chain = [r for r in rows if r["expiry"].date() == expiry_date]
            typed = [r for r in chain if r["option_type"] == wanted_type]
            if not typed:
                continue
            hints = [r["spot_hint"] for r in chain if r["spot_hint"]]
            if hints:
                spot = sorted(hints)[len(hints) // 2]
                spot_source = "catalog underlying price"
            else:
                strikes = sorted(r["strike"] for r in chain)
                spot = strikes[len(strikes) // 2]
                spot_source = "median listed strike (no quote feed)"
            typed.sort(key=lambda r: abs(r["strike"] - spot))
            chosen = dict(typed[0])
            chosen["spot_estimate"] = spot
            chosen["spot_source"] = spot_source
            chosen["underlying"] = underlying
            return chosen
    return None


# ---------------------------------------------------------------------------
# State file: monotone order counter plus what this bot believes it opened.
# The venue's positions/orders are always re-read and win over this file;
# the file only supplies entry premiums and the tagging counter.
# ---------------------------------------------------------------------------

def load_state(path):
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        if isinstance(state, dict):
            state.setdefault("counter", 0)
            state.setdefault("entries", {})
            state.setdefault("exited", {})
            state.setdefault("us_attempts", [])
            state.setdefault("us_filled", False)
            return state
    return {"counter": 0, "entries": {}, "exited": {},
            "us_attempts": [], "us_filled": False}


def save_state(path, state):
    if not path:
        return
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def format_qty(qty, step):
    decimals = 0
    probe = step
    while probe < 1 and decimals < 8:
        probe *= 10
        decimals += 1
    text = "%.*f" % (decimals, qty)
    return text.rstrip("0").rstrip(".") if "." in text else text


def floor_to_step(qty, step):
    if step <= 0:
        return qty
    return round(math.floor(qty / step + 1e-9) * step, 8)


# ---------------------------------------------------------------------------
# Order placement.  The counter is allocated and persisted before the POST,
# so a crash mid-order can never reuse a client_order_id.  A POST is sent
# exactly once: if the answer is lost, the next tick reconciles from the
# venue's order list instead of risking a duplicate fill.
# ---------------------------------------------------------------------------

class Trader:
    def __init__(self, api_key, commit8, state, state_path, dry_run):
        self.api_key = api_key
        self.commit8 = commit8
        self.state = state
        self.state_path = state_path
        self.dry_run = dry_run
        self.planned = 0
        self.hard_error = False

    def place_order(self, symbol, side, qty_text, reason):
        """Returns (accepted, response_dict).  Dry runs only log the plan."""
        if self.dry_run:
            self.planned += 1
            client_id = "mf1.%s.%d" % (
                self.commit8, int(self.state.get("counter", 0)) + self.planned)
            log("PLAN %s %s qty=%s id=%s (%s)"
                % (side.upper(), symbol, qty_text, client_id, reason))
            return True, {"status": "planned", "client_order_id": client_id}
        self.state["counter"] = int(self.state.get("counter", 0)) + 1
        client_id = "mf1.%s.%d" % (self.commit8, self.state["counter"])
        save_state(self.state_path, self.state)
        payload = {
            "client_order_id": client_id,
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "market",
            "qty": qty_text,
            "time_in_force": "gtc",
        }
        try:
            response = http_json(PREDICTED_BASE + "/v1/orders",
                                 api_key=self.api_key, payload=payload)
        except (RuntimeError, urllib.error.URLError, TimeoutError) as error:
            self.hard_error = True
            log("ORDER ERROR %s %s qty=%s id=%s: %s (not retried)"
                % (side.upper(), symbol, qty_text, client_id, error))
            return False, {}
        order = response
        if isinstance(response, dict):
            for key in ("order", "data", "result"):
                if isinstance(response.get(key), dict):
                    order = response[key]
                    break
        status = str(first_present(order, ("status", "state")) or "accepted").lower()
        accepted = status not in ("rejected", "cancelled", "canceled",
                                  "failed", "error", "expired")
        log("ORDER %s %s qty=%s id=%s -> %s (%s)"
            % (side.upper(), symbol, qty_text, client_id, status, reason))
        return accepted, order if isinstance(order, dict) else {}


def fill_price_from(order, fallback):
    price = to_float(first_present(
        order, ("avg_fill_price", "filled_avg_price", "average_fill_price",
                "fill_price", "avg_price", "price")))
    if price and price > 0 and fallback and 0.2 * fallback < price < 5 * fallback:
        return price
    return fallback


def run_tick(mode, commit8, state_path):
    now = datetime.now(timezone.utc)
    dry_run = mode == "dry-run"
    api_key = os.environ.get("PREDICTED_API_KEY") or None
    if mode == "once" and not api_key:
        log("PREDICTED_API_KEY is not set; refusing to trade blind")
        return 2
    state = load_state(state_path)

    account = {"equity": None, "cash": None, "buying_power": None}
    positions, orders = [], []
    catalog = {}
    if api_key:
        account = fetch_account(api_key)
        positions = fetch_positions(api_key)
        orders = fetch_orders(api_key)
        for underlying in DERIBIT_UNDERLYINGS:
            catalog.update(fetch_catalog(api_key, underlying))
    else:
        log("no PREDICTED_API_KEY: public Deribit data only, no account view")

    quotes = fetch_deribit_quotes()
    momentum = {coin: fetch_momentum(coin) for coin in ("BTC", "ETH")}
    candidates = build_candidates(catalog, quotes, now) if catalog else []

    equity = account["equity"]
    filled = [o for o in orders if order_is_filled(o)
              and (parse_deribit_symbol(o["symbol"])
                   or parse_occ_symbol(o["symbol"]))]
    log("tick mode=%s equity=%s cash=%s positions=%d filled_option_orders=%d "
        "candidates=%d momentum BTC=%+.2f%% ETH=%+.2f%%"
        % (mode,
           "%.2f" % equity if equity is not None else "?",
           "%.2f" % account["cash"] if account["cash"] is not None else "?",
           len(positions), len(filled), len(candidates),
           momentum["BTC"] * 100, momentum["ETH"] * 100))
    for position in positions:
        log("  position %s qty=%s avg=%s"
            % (position["symbol"], position["qty"], position["avg_price"]))

    if mode == "check":
        for coin in ("BTC", "ETH"):
            for option_type in ("call", "put"):
                group = [c for c in candidates
                         if c["coin"] == coin and c["option_type"] == option_type]
                group.sort(key=lambda c: abs(math.log(c["strike"] / c["spot"])))
                for cand in group[:3]:
                    log("  candidate %s spot=%.0f strike=%.0f days=%.1f "
                        "bid=%.2f ask=%.2f spread=%.1f%% oi=%.0f"
                        % (cand["symbol"], cand["spot"], cand["strike"],
                           cand["days"], cand["bid"], cand["ask"],
                           cand["spread_fraction"] * 100, cand["open_interest"]))
        session_open, ny_date = nyse_session(now)
        log("NYSE regular session open=%s (New York date %s)"
            % (session_open, ny_date))
        return 0

    if now < WINDOW_OPEN or now > WINDOW_CLOSE:
        log("outside the race window %s..%s; placing no orders"
            % (WINDOW_OPEN.isoformat(), WINDOW_CLOSE.isoformat()))
        return 0
    if equity is None or equity <= 0:
        log("equity unknown or non-positive; placing no orders")
        return 1

    trader = Trader(api_key, commit8, state, state_path, dry_run)
    entries = state.setdefault("entries", {})
    exited = state.setdefault("exited", {})
    cooled_down = set()
    for symbol, when in exited.items():
        try:
            moment = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
            if now - moment < timedelta(hours=REENTRY_COOLDOWN_HOURS):
                cooled_down.add(symbol)
        except ValueError:
            continue

    deribit_positions = [p for p in positions if parse_deribit_symbol(p["symbol"])]
    us_positions = [p for p in positions if parse_occ_symbol(p["symbol"])]
    for position in positions:
        if position["qty"] < 0:
            log("WARNING short position %s qty=%s; this bot only opens long "
                "premium and will not add to it"
                % (position["symbol"], position["qty"]))

    # --- Exits first: realise gains, cut losses, dodge expiry week. -------
    exiting = set()
    for position in deribit_positions:
        if position["qty"] <= 0:
            continue
        symbol = position["symbol"]
        parsed = parse_deribit_symbol(symbol)
        days = (parsed["expiry"] - now).total_seconds() / 86400.0
        quote = quotes.get(symbol) or {}
        bid = quote.get("bid")
        entry = entries.get(symbol) or {}
        entry_premium = to_float(entry.get("premium_per_coin"))
        if entry_premium is None and position["avg_price"]:
            # Trust the venue average only if it is the same order of
            # magnitude as the live bid (a unit guard, as with quotes).
            if bid and 0.05 * bid < position["avg_price"] < 20 * bid:
                entry_premium = position["avg_price"]
        reason = None
        if days < EXIT_DAYS_TO_EXPIRY:
            reason = "expiry in %.1f days" % days
        elif bid and entry_premium:
            pnl = bid / entry_premium - 1.0
            if pnl >= TAKE_PROFIT:
                reason = "take profit %+.0f%%" % (pnl * 100)
            elif pnl <= STOP_LOSS:
                reason = "stop loss %+.0f%%" % (pnl * 100)
        if not reason:
            continue
        if not bid:
            log("exit wanted for %s (%s) but no Deribit bid; holding"
                % (symbol, reason))
            continue
        step = DEFAULT_QTY_STEP[parsed["coin"]]
        qty_text = format_qty(position["qty"], step)
        accepted, _order = trader.place_order(symbol, "sell", qty_text, reason)
        if accepted:
            exiting.add(symbol)
            if not dry_run:
                entries.pop(symbol, None)
                exited[symbol] = now.isoformat()
                save_state(state_path, state)
        if trader.hard_error:
            log("stopping tick after order error; reconcile next tick")
            return 1

    held = [p for p in deribit_positions
            if p["qty"] > 0 and p["symbol"] not in exiting]
    held_symbols = {p["symbol"] for p in held}
    held_expiries = {parse_deribit_symbol(p["symbol"])["expiry"].date()
                     for p in held}

    # Open premium at risk, marked at bid/mark where a quote exists.
    exposure = 0.0
    for position in held:
        quote = quotes.get(position["symbol"]) or {}
        mark = quote.get("mark") or quote.get("bid") or quote.get("ask")
        if mark:
            exposure += position["qty"] * mark
        else:
            exposure += to_float((entries.get(position["symbol"]) or {})
                                 .get("cost_usd"), 0.0) or 0.0
    for position in us_positions:
        if position["qty"] > 0:
            exposure += to_float((entries.get(position["symbol"]) or {})
                                 .get("cost_usd"), 0.0) or 0.0
    log("open premium exposure ~%.2f (cap %.2f = %.0f%% of equity)"
        % (exposure, TOTAL_PREMIUM_CAP * equity, TOTAL_PREMIUM_CAP * 100))

    buying_power = account["buying_power"]
    spent_this_tick = 0.0

    # --- US listed leg: one contract, once per session until filled. ------
    us_filled = bool(state.get("us_filled")) or bool(us_positions) or any(
        parse_occ_symbol(o["symbol"]) for o in filled)
    if us_filled:
        if not dry_run and not state.get("us_filled"):
            state["us_filled"] = True
            save_state(state_path, state)
        log("US listed leg already filled; NYSE grid requirement met")
    else:
        session_open, ny_date = nyse_session(now)
        attempted = ny_date.isoformat() in state.get("us_attempts", [])
        cash = account["cash"] if account["cash"] is not None else buying_power
        if not session_open:
            log("US listed leg pending; NYSE regular session is closed")
        elif attempted:
            log("US listed leg already attempted this session (%s)" % ny_date)
        elif equity < US_MIN_EQUITY or (cash is not None and cash < US_MIN_CASH):
            log("US listed leg skipped: equity/cash below the safety floor "
                "(equity=%s cash=%s)" % (equity, cash))
        elif not api_key:
            log("US listed leg cannot be planned without the catalog (no key)")
        else:
            # US chains are far larger than Deribit's; page deeper so the
            # near-expiry strikes are not cut off by the default page cap.
            catalogs = {u: fetch_catalog(api_key, u, max_pages=60)
                        for u in US_UNDERLYINGS}
            prefer_put = (momentum["BTC"] + momentum["ETH"]) / 2.0 < -0.03
            chosen = pick_us_contract(catalogs, now, prefer_put)
            if not chosen:
                log("US listed leg: no tradable SPY/QQQ contract in the "
                    "%d-%d day expiry band" % (US_MIN_DAYS_TO_EXPIRY,
                                               US_MAX_DAYS_TO_EXPIRY))
            else:
                if not dry_run:
                    state.setdefault("us_attempts", []).append(ny_date.isoformat())
                    save_state(state_path, state)
                reason = ("NYSE-grid leg: %s %s strike %.0f expiry %s, spot "
                          "estimate %.0f via %s; premium unverifiable without "
                          "a quote feed, hence one contract"
                          % (chosen["underlying"], chosen["option_type"],
                             chosen["strike"], chosen["expiry"].date(),
                             chosen["spot_estimate"], chosen["spot_source"]))
                accepted, order = trader.place_order(
                    chosen["symbol"], "buy", "1", reason)
                if accepted and not dry_run:
                    entries[chosen["symbol"]] = {
                        "venue": chosen["venue"], "qty": 1,
                        "premium_per_coin": None, "cost_usd": None,
                        "opened_at": now.isoformat(),
                        "note": "US listed; premium unknown before fill",
                    }
                    if order_is_filled({"status": str(
                            first_present(order, ("status", "state")) or "").lower(),
                            "filled_qty": to_float(first_present(
                                order, ("filled_qty", "filled_quantity")), 0.0)}):
                        state["us_filled"] = True
                    save_state(state_path, state)
                if trader.hard_error:
                    log("stopping tick after order error; reconcile next tick")
                    return 1

    # --- Deribit ladder entries. -------------------------------------------
    final_day = now >= FINAL_DAY_START
    if final_day and len(filled) >= MIN_FILLS_WANTED:
        log("final day and fill count is healthy; no fresh Deribit premium")
        return 0
    urgent = (len(filled) < MIN_FILLS_WANTED
              and WINDOW_CLOSE - now < timedelta(hours=48))
    max_new = MAX_NEW_PER_TICK_URGENT if urgent else MAX_NEW_PER_TICK

    desired = {}
    existing = {}
    for coin in ("BTC", "ETH"):
        # Momentum tilts the mix but never empties one side: a one-way book
        # is exactly the variance gamma 10 punishes.
        call_share = min(0.7, max(0.3, 0.5 + 2.5 * momentum[coin]))
        slots = TARGET_DERIBIT_POSITIONS // 2
        n_call = min(slots - 1, max(1, round(slots * call_share)))
        desired[(coin, "call")] = n_call
        desired[(coin, "put")] = slots - n_call
        existing[(coin, "call")] = 0
        existing[(coin, "put")] = 0
    for position in held:
        parsed = parse_deribit_symbol(position["symbol"])
        existing[(parsed["coin"], parsed["option_type"])] += 1

    remaining_slots = TARGET_DERIBIT_POSITIONS - len(held)
    budget_left = TOTAL_PREMIUM_CAP * equity - exposure
    new_orders = 0
    attempts = 0
    while new_orders < max_new and remaining_slots > 0 and budget_left > 0:
        deficits = {group: desired[group] - existing[group] for group in desired}
        group = max(deficits, key=lambda g: (deficits[g], g[0] == "BTC"))
        if deficits[group] <= 0:
            break
        coin, option_type = group
        cand = pick_candidate(candidates, coin, option_type,
                              existing[group], held_symbols, held_expiries,
                              cooled_down)
        if cand is None:
            desired[group] = existing[group]  # nothing sane to buy; move on
            continue
        budget = min(PER_POSITION_CAP * equity, budget_left / remaining_slots)
        qty = floor_to_step(budget / cand["ask"], cand["qty_step"])
        if qty < cand["min_qty"]:
            # Only stretch to the venue minimum if it still respects every cap.
            if (cand["min_qty"] * cand["ask"] <= PER_POSITION_CAP * equity
                    and cand["min_qty"] * cand["ask"] <= budget_left):
                qty = cand["min_qty"]
            else:
                desired[group] = existing[group]
                log("skip %s: minimum qty premium %.2f exceeds budget %.2f"
                    % (cand["symbol"], cand["min_qty"] * cand["ask"], budget))
                continue
        cost = qty * cand["ask"]
        fee_estimate = min(0.0003 * cand["spot"] * qty, 0.125 * cost)
        if cost > 0.25 * equity:
            desired[group] = existing[group]
            continue
        if buying_power is not None and spent_this_tick + cost + fee_estimate \
                > 0.95 * buying_power:
            log("buying power guard stops further entries this tick")
            break
        attempts += 1
        if attempts > max_new + 4:
            log("too many rejected attempts this tick; stopping entries")
            break
        reason = ("%s %s ladder slot %d, strike %.0f spot %.0f, %.0f days, "
                  "ask %.2f, premium %.2f (%.2f%% equity), momentum %+.2f%%"
                  % (coin, option_type, existing[group] + 1, cand["strike"],
                     cand["spot"], cand["days"], cand["ask"], cost,
                     cost / equity * 100, momentum[coin] * 100))
        accepted, order = trader.place_order(
            cand["symbol"], "buy", format_qty(qty, cand["qty_step"]), reason)
        if trader.hard_error:
            log("stopping tick after order error; reconcile next tick")
            return 1
        # Whether it filled or was refused, do not chase the same contract
        # again this tick.
        held_symbols.add(cand["symbol"])
        cooled_down.add(cand["symbol"])
        if not accepted:
            continue
        premium = fill_price_from(order, cand["ask"])
        if not dry_run:
            entries[cand["symbol"]] = {
                "venue": cand["venue"], "qty": qty,
                "premium_per_coin": premium, "cost_usd": qty * premium,
                "opened_at": now.isoformat(),
            }
            save_state(state_path, state)
        existing[group] += 1
        held_expiries.add(cand["expiry"].date())
        exposure += cost
        budget_left -= cost
        spent_this_tick += cost + fee_estimate
        remaining_slots -= 1
        new_orders += 1

    log("tick done: new Deribit entries=%d exposure~%.2f counter=%s"
        % (new_orders, exposure, state.get("counter")))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Muara Defined Risk: long-premium options bot for "
                    "predicted.gg (paper trading, options only).")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true",
                      help="run one live tick (may place tagged orders)")
    mode.add_argument("--check", action="store_true",
                      help="read-only: equity, positions, candidates")
    mode.add_argument("--dry-run", action="store_true",
                      help="plan orders and log them, place nothing")
    parser.add_argument("--commit8", default=None,
                        help="first 8 hex chars of the submitted commit; "
                             "required for --once, used to tag orders")
    parser.add_argument("--state", default="state.json",
                        help="state file path (default: state.json)")
    args = parser.parse_args(argv)

    if args.once:
        selected = "once"
    elif args.check:
        selected = "check"
    else:
        selected = "dry-run"
    commit8 = (args.commit8 or "").lower()
    if selected == "once" and not re.fullmatch(r"[0-9a-f]{8}", commit8):
        parser.error("--once requires --commit8 with exactly 8 hex characters")
    if commit8 and not re.fullmatch(r"[0-9a-f]{8}", commit8):
        parser.error("--commit8 must be exactly 8 hex characters")
    if not commit8:
        commit8 = "00000000"
    try:
        return run_tick(selected, commit8, args.state)
    except (RuntimeError, urllib.error.URLError, TimeoutError,
            json.JSONDecodeError, OSError) as error:
        log("fatal: %s" % error)
        return 1


if __name__ == "__main__":
    sys.exit(main())
