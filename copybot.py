"""
Polymarket copy bot.

Watches target wallets and copies their trades, sized to your budget.

  COPY_MODE=paper (default)  pretend money, real order-book prices
  COPY_MODE=live             real orders through Polymarket's SDK

Environment variables
---------------------
TELEGRAM_TOKEN        Bot token from @BotFather (a NEW bot, not Wallet Radar's)
TELEGRAM_CHAT_ID      Your chat id
COPY_TARGETS          Optional starting list "0xaddress:paddaa,0xaddress:MEPP".
                      Easier: use /add 0xaddress in Telegram.
COPY_MODE             paper | live
COPY_BUDGET           Paper mode starting budget in $ (default 100)
MAX_TRADE_PCT         Max % of the bankroll in one trade (default 10)
MAX_TRADE_USD         Live: hard cap per trade in $ (default 10)
MAX_DAILY_USD         Live: max $ of buys per day (default 50)
MAX_CHASE_CENTS       Starting price-move limit: skip a buy if the best price
                      is this many cents above what they paid (default 6).
                      Change it with /chase
SELL_SLIPPAGE_CENTS   Sell down to this many cents below their sell price
                      (default 10)
MAX_TRADE_AGE_MIN     Ignore trades older than this when first seen (default 15)
POLL_SECONDS          How often to check the wallets (default 30)
SAVE_UP_HOURS         How long small buys are saved up per market (default 4)
SIZE_MULTIPLIER       Starting multiplier (default 3); change it with /multiplier
DATA_DIR              Folder for state files (point it at a Railway volume)

Live mode only (from a SEPARATE Polymarket account holding only the copy money):
POLYMARKET_PRIVATE_KEY               Settings > Private Key > Start Export
POLYMARKET_WALLET_ADDRESS            The account's wallet address (profile menu)
POLYMARKET_RELAYER_API_KEY           Settings > API Keys > Relayer API Keys
POLYMARKET_RELAYER_API_KEY_ADDRESS   The signer address shown with that key
"""

import asyncio
import datetime
import html
import json
import logging
import math
import os
import re
import sys
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from zoneinfo import ZoneInfo

import aiohttp
from telegram import BotCommand, Update
from telegram.ext import Application, CommandHandler, ContextTypes, filters

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

LIVE = os.environ.get("COPY_MODE", "paper").strip().lower() == "live"
MODE = "LIVE" if LIVE else "PAPER"

COPY_BUDGET = float(os.environ.get("COPY_BUDGET", "100"))
MAX_TRADE_PCT = float(os.environ.get("MAX_TRADE_PCT", "10"))
DEFAULT_MULTIPLIER = float(os.environ.get("SIZE_MULTIPLIER", "3"))
MULTIPLIER_RANGE = (0.1, 20.0)
MAX_TRADE_USD = float(os.environ.get("MAX_TRADE_USD", "10"))
MAX_DAILY_USD = float(os.environ.get("MAX_DAILY_USD", "50"))
DEFAULT_CHASE_CENTS = float(os.environ.get("MAX_CHASE_CENTS", "6"))
CHASE_RANGE = (0.0, 30.0)
SELL_SLIPPAGE = float(os.environ.get("SELL_SLIPPAGE_CENTS", "10")) / 100
MAX_TRADE_AGE = int(float(os.environ.get("MAX_TRADE_AGE_MIN", "15")) * 60)
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "30"))
DATA_DIR = os.environ.get("DATA_DIR", ".")

PRIVATE_KEY = os.environ.get("POLYMARKET_PRIVATE_KEY", "").strip()
WALLET_ADDRESS = os.environ.get("POLYMARKET_WALLET_ADDRESS", "").strip()
RELAYER_KEY = os.environ.get("POLYMARKET_RELAYER_API_KEY", "").strip()
RELAYER_KEY_ADDRESS = os.environ.get("POLYMARKET_RELAYER_API_KEY_ADDRESS", "").strip()

STATE_FILE = os.path.join(DATA_DIR, "copy_state_live.json" if LIVE else "copy_state.json")
LOCAL_TZ = ZoneInfo("Europe/London")

ACTIVITY_URL = "https://data-api.polymarket.com/v2/activity"
POSITIONS_URL = "https://data-api.polymarket.com/v2/positions"
VALUE_URL = "https://data-api.polymarket.com/v2/value"
BOOK_URL = "https://clob.polymarket.com/book"
GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"

# Copies too small for Polymarket's minimum are saved up per market for
# this long, and placed once they add up to a valid order.
PENDING_TTL = int(float(os.environ.get("SAVE_UP_HOURS", "4")) * 3600)
UNCONFIRMED_TTL = 10 * 60      # how long to wait for a delayed order to show up
LOOKBACK = 5 * 60              # re-read 5 min of activity to catch late rows
SEEN_TTL = 3 * 24 * 60 * 60
HISTORY_MAX = 300
DEFAULT_MIN_SHARES = 5.0

# Polymarket "close-only" jurisdictions (website and API), Nov 2026.
# Buying is refused from these; selling is still allowed.
CLOSE_ONLY = {
    "AR", "AU", "BY", "BE", "BI", "BR", "CF", "CD", "ET", "FR", "DE", "IQ",
    "IT", "LB", "LY", "MM", "NZ", "NI", "KP", "PL", "RU", "SG", "SO", "SK",
    "SS", "SD", "TW", "TH", "GB", "US", "UM", "VE", "YE", "ZW",
}
CLOSE_ONLY_REGIONS = {"CA-BC", "CA-ON", "CA-AB", "CA-QC"}
# "Close-only on the Polymarket frontend; the API itself is not restricted."
# Polymarket's location check can still say blocked=true here because of the
# website rule, so these countries are treated as allowed for API orders.
# (Malta is frontend-only for sports alone, so it is left out.)
API_ALLOWED = {"IE", "JP", "NL", "KR"}

REJECT_REASONS = {
    "not_enough_balance": "not enough cash in the copy wallet",
    "fak_not_filled": "nobody selling at or below the price limit",
    "fok_not_filled": "nobody selling at or below the price limit",
    "market_not_ready": "market not open for orders yet",
    "unmatched": "order didn't match",
}

logging.basicConfig(
    stream=sys.stdout,  # stdout, so Railway doesn't tag every line [err]
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("copybot")


def parse_targets(raw: str) -> dict:
    targets = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        address, _, label = part.partition(":")
        address = address.strip().lower()
        targets[address] = label.strip() or f"{address[:6]}...{address[-4:]}"
    return targets


# Always copied unless you /remove them. A fresh deploy with no saved data
# starts with these, so they never need adding by hand.
DEFAULT_TARGETS = {
    "0x60a92c8620846d81f5ea17b0564e0d4b7c545a71": "paddaa",
    "0x6d9fc316c3b8377060a44b852ba664adbfd59790": "MEPP",
}
ENV_TARGETS = parse_targets(os.environ.get("COPY_TARGETS", ""))
ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def new_state() -> dict:
    return {
        "started_at": int(time.time()),
        "paused": LIVE,       # live starts paused until you /resume
        "armed_once": False,
        "last_seen": {},
        "seen": {},
        "cash": 0.0 if LIVE else COPY_BUDGET,   # live reads the real balance
        "start_budget": None if LIVE else COPY_BUDGET,
        "positions": {},      # "wallet|asset" -> position
        "pending_buys": {},   # "wallet|asset" -> {usd, count, first_ts}
        "pending_sells": {},  # "wallet|asset" -> shares
        "unconfirmed": {},    # token -> order sent but fill not yet known
        "daily": {"date": "", "spent": 0.0},
        "stats": {},          # wallet -> {copied, skipped, realized}
        "history": [],
        "targets": {},        # address -> name, managed with /add and /remove
        "targets_seeded": False,
        "multiplier": DEFAULT_MULTIPLIER,  # you bet N x their % (/multiplier)
        "chase_cents": DEFAULT_CHASE_CENTS,  # price-move limit (/chase)
        "removed_defaults": [],  # built-in wallets you took off with /remove
    }


def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
        base = new_state()
        base.update(state)
        return base
    except FileNotFoundError:
        return new_state()
    except Exception as e:
        logger.error(f"State load failed, starting fresh: {e}")
        return new_state()


def save_state(state: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


STATE = load_state()


def multiplier() -> float:
    return float(STATE.get("multiplier") or DEFAULT_MULTIPLIER)


def chase() -> float:
    """Price-move limit in dollars (6c -> 0.06)."""
    value = STATE.get("chase_cents")
    return float(DEFAULT_CHASE_CENTS if value is None else value) / 100


def targets() -> dict:
    """Wallets being copied: the built-in ones (unless removed) plus /add-ed."""
    removed = set(STATE.get("removed_defaults") or [])
    for address, label in DEFAULT_TARGETS.items():
        if address not in removed:
            STATE["targets"].setdefault(address, label)
    if not STATE.get("targets_seeded"):
        for address, label in ENV_TARGETS.items():
            STATE["targets"].setdefault(address, label)
        STATE["targets_seeded"] = True
    return STATE["targets"]


def wallet_stats(wallet: str) -> dict:
    return STATE["stats"].setdefault(
        wallet, {"copied": 0, "skipped": 0, "realized": 0.0})


def add_history(entry: dict):
    STATE["history"].append(entry)
    del STATE["history"][:-HISTORY_MAX]


def spent_today() -> float:
    today = datetime.datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    if STATE["daily"].get("date") != today:
        STATE["daily"] = {"date": today, "spent": 0.0}
    return STATE["daily"]["spent"]


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


async def get_json(session, url, params=None, timeout=15):
    async with session.get(
        url, params=params, timeout=aiohttp.ClientTimeout(total=timeout)
    ) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"{url} -> {resp.status}: {body[:200]}")
        return await resp.json(content_type=None)


async def fetch_trades(session, address: str, since: int) -> list[dict]:
    """TRADE rows since `since` (minus a small overlap), oldest first."""
    params = {
        "user": address,
        "type": "TRADE",
        "limit": 500,
        "start": max(1, since - LOOKBACK),
    }
    rows, cursor = [], None
    for _ in range(5):
        if cursor:
            params["cursor"] = cursor
        body = await get_json(session, ACTIVITY_URL, params)
        if not isinstance(body, dict):
            raise RuntimeError(f"Unexpected activity body: {str(body)[:200]}")
        for row in body.get("data") or []:
            if isinstance(row, dict) and not row.get("is_combo"):
                rows.append(row)
        cursor = (body.get("pagination") or {}).get("next_cursor")
        if not cursor:
            break
    rows.sort(key=lambda r: int(r.get("timestamp") or 0))
    return rows


_value_cache: dict = {}


async def fetch_portfolio_value(session, address: str) -> float:
    cached = _value_cache.get(address)
    if cached and time.time() - cached[1] < 600:
        return cached[0]
    body = await get_json(session, VALUE_URL, {"user": address})
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, list):
        data = data[0] if data else {}
    value = float((data or {}).get("value") or 0)
    _value_cache[address] = (value, time.time())
    return value


async def fetch_wallet_positions(session, address, condition_id=None) -> list[dict]:
    params = {"user": address, "limit": 500}
    if condition_id:
        params["condition"] = condition_id
    body = await get_json(session, POSITIONS_URL, params)
    rows = body.get("data") if isinstance(body, dict) else None
    return [r for r in (rows or []) if isinstance(r, dict)]


async def fetch_held(session, address, condition_id, token_id) -> float:
    """Shares `address` holds of this outcome right now."""
    for row in await fetch_wallet_positions(session, address, condition_id):
        if str(row.get("token_id")) == str(token_id):
            return float(row.get("current_size") or 0)
    return 0.0


async def fetch_book(session, token_id: str) -> dict:
    body = await get_json(session, BOOK_URL, {"token_id": token_id})

    def levels(side):
        out = []
        for lvl in body.get(side) or []:
            try:
                out.append((float(lvl["price"]), float(lvl["size"])))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def number(key, default):
        try:
            return float(body.get(key) or default)
        except (TypeError, ValueError):
            return default

    return {
        "asks": sorted(levels("asks")),                # cheapest first
        "bids": sorted(levels("bids"), reverse=True),  # highest first
        "min_shares": number("min_order_size", DEFAULT_MIN_SHARES),
        "tick": number("tick_size", 0.01),
    }


async def fetch_resolution(session, condition_id: str, outcome: str):
    """Return final price (1.0 / 0.0) if the market has resolved, else None."""
    for extra in ({}, {"closed": "true"}):
        markets = await get_json(
            session, GAMMA_MARKETS_URL,
            {"condition_ids": condition_id, **extra})
        if isinstance(markets, list) and markets:
            m = markets[0]
            if not m.get("closed"):
                return None
            try:
                outcomes = json.loads(m.get("outcomes") or "[]")
                prices = [float(p) for p in json.loads(m.get("outcomePrices") or "[]")]
            except (TypeError, ValueError):
                return None
            for name, price in zip(outcomes, prices):
                if str(name).lower() == str(outcome).lower():
                    if price >= 0.99:
                        return 1.0
                    if price <= 0.01:
                        return 0.0
            return None
    return None


_geo_cache = {"at": 0, "info": None}


async def check_location(session) -> dict:
    """Ask Polymarket once whether this server's IP may trade.

    The answer is kept for as long as the bot runs: the Railway region is
    fixed, so the location can only change on a redeploy, which restarts
    the bot and checks again. A failed check is retried at most hourly.
    """
    info = _geo_cache["info"]
    if info and (info["status"] != "unknown" or time.time() - _geo_cache["at"] < 3600):
        return info
    try:
        body = await get_json(session, GEOBLOCK_URL)
        country = str(body.get("country") or "").upper()
        region = str(body.get("region") or "").upper()
        full_region = f"{country}-{region}" if region else ""
        # Polymarket's published tiers decide; its blocked flag only fills in
        # for countries those tiers don't cover.
        if country in CLOSE_ONLY or full_region in CLOSE_ONLY_REGIONS:
            status = "close-only"
        elif country in API_ALLOWED:
            status = "allowed"
        elif body.get("blocked"):
            status = "blocked"
        else:
            status = "allowed"
        logger.info(f"Location check: {body} -> {status}")
        info = {"country": country, "region": region, "status": status}
    except Exception as e:
        logger.warning(f"Geoblock check failed: {e}")
        info = {"country": "?", "region": "", "status": "unknown"}
    _geo_cache.update(at=time.time(), info=info)
    return info


# ---------------------------------------------------------------------------
# Order book maths
# ---------------------------------------------------------------------------


def walk_asks(asks, usd, max_price):
    """Spend up to `usd` on asks priced <= max_price. Returns (shares, avg)."""
    shares = cost = 0.0
    for price, size in asks:
        if price > max_price + 1e-9 or usd - cost <= 1e-9:
            break
        take = min(size, (usd - cost) / price)
        shares += take
        cost += take * price
    avg = cost / shares if shares else 0.0
    shares = int(shares * 100) / 100  # Polymarket sizes use 2 decimals
    return shares, round(avg, 4)


def walk_bids(bids, shares_wanted, min_price):
    """Sell up to `shares_wanted` into bids >= min_price. Returns (shares, proceeds)."""
    sold = proceeds = 0.0
    for price, size in bids:
        if price < min_price - 1e-9 or shares_wanted - sold <= 1e-9:
            break
        take = min(size, shares_wanted - sold)
        sold += take
        proceeds += take * price
    return round(sold, 2), round(proceeds, 4)


def snap_tick(price: float, tick: float, rounding) -> str:
    """Round a price onto the market's tick grid, kept inside (0, 1)."""
    t = Decimal(str(tick or 0.01))
    v = (Decimal(str(price)) / t).to_integral_value(rounding=rounding) * t
    v = max(t, min(v, Decimal(1) - t))
    return format(v.normalize(), "f")


def floor_tick(price: float, tick: float) -> str:
    return snap_tick(price, tick, ROUND_FLOOR)


def ceil_tick(price: float, tick: float) -> str:
    return snap_tick(price, tick, ROUND_CEILING)


# ---------------------------------------------------------------------------
# Executors: where orders actually go
# ---------------------------------------------------------------------------


class PaperExecutor:
    """Fills against the live order book with pretend cash."""
    live = False
    ready = True
    wallet = ""

    async def start(self):
        return None

    async def cash(self, fresh=False) -> float:
        return STATE["cash"]

    async def buy(self, session, token, usd, max_price, book) -> dict:
        shares, avg = walk_asks(book["asks"], usd, max_price)
        if shares <= 0:
            return {"status": "rejected", "reason": REJECT_REASONS["fak_not_filled"]}
        cost = round(shares * avg, 4)
        STATE["cash"] = round(STATE["cash"] - cost, 4)
        return {"status": "filled", "shares": shares, "usd": cost}

    async def sell(self, session, token, shares, min_price, book) -> dict:
        sold, proceeds = walk_bids(book["bids"], shares, min_price)
        if sold <= 0:
            return {"status": "rejected", "reason": "no buyers near their price"}
        STATE["cash"] = round(STATE["cash"] + proceeds, 4)
        return {"status": "filled", "shares": sold, "usd": proceeds}

    async def held(self, session, condition_id, token) -> float | None:
        return None  # paper: trust our own ledger

    async def close(self):
        return None


class LiveExecutor:
    """Real orders through Polymarket's official Python SDK."""
    live = True

    def __init__(self):
        self.client = None
        self.ready = False
        self.wallet = WALLET_ADDRESS
        self.problem = ""
        self._cash = (0.0, 0.0)

    async def start(self) -> list[str]:
        """Connect, check the account can trade, set up approvals. Returns notes."""
        notes = []
        if not PRIVATE_KEY:
            self.problem = "POLYMARKET_PRIVATE_KEY is not set"
            return notes
        from polymarket import AsyncSecureClient, RelayerApiKey

        api_key = None
        if RELAYER_KEY and RELAYER_KEY_ADDRESS:
            try:
                api_key = RelayerApiKey(key=RELAYER_KEY, address=RELAYER_KEY_ADDRESS)
            except Exception as e:
                self.problem = f"POLYMARKET_RELAYER_API_KEY_ADDRESS looks wrong: {str(e)[:150]}"
                return notes
        try:
            self.client = await AsyncSecureClient.create(
                private_key=PRIVATE_KEY,
                wallet=WALLET_ADDRESS or None,
                api_key=api_key,
            )
        except Exception as e:
            self.problem = f"couldn't log in to Polymarket: {str(e)[:200]}"
            return notes
        self.wallet = str(self.client.wallet)

        try:
            if await self.client.get_closed_only_mode():
                self.problem = ("Polymarket has this account in close-only mode "
                                "(it can sell but not buy)")
                return notes
        except Exception as e:
            notes.append(f"Couldn't check close-only mode: {str(e)[:120]}")

        try:
            approvals = await self.client.get_trading_approvals_state()
            if not approvals.is_fully_approved:
                if api_key is None:
                    self.problem = ("trading approvals are missing and no Relayer API key "
                                    "is set, so the bot can't add them")
                    return notes
                await self.client.setup_trading_approvals()
                notes.append("Trading approvals were missing, so the bot set them up.")
        except Exception as e:
            notes.append(f"Approval check failed ({str(e)[:120]}); "
                         "orders may be rejected until it's fixed.")

        self.ready = True
        return notes

    async def cash(self, fresh=False) -> float:
        if fresh or time.time() - self._cash[1] > 30:
            bal = await self.client.get_balance_allowance(asset_type="COLLATERAL")
            self._cash = (bal.balance / 1_000_000, time.time())
        return self._cash[0]

    def _result(self, resp) -> dict:
        self._cash = (0.0, 0.0)  # balance changed: re-read next time
        if not getattr(resp, "ok", False):
            code = getattr(resp, "code", "unknown")
            logger.warning(f"Order rejected: {code} {getattr(resp, 'message', '')}")
            return {"status": "rejected",
                    "reason": REJECT_REASONS.get(code, getattr(resp, "message", code))}
        if resp.status == "matched":
            a, b = float(resp.making_amount), float(resp.taking_amount)
            # One side is shares, the other dollars. At prices under $1 the
            # share count is always the bigger number.
            shares, usd = max(a, b), min(a, b)
            if shares <= 0:
                return {"status": "rejected", "reason": "nothing filled"}
            return {"status": "filled", "shares": round(shares, 2), "usd": round(usd, 4),
                    "order_id": resp.order_id}
        return {"status": "delayed", "order_id": resp.order_id}

    def _error(self, e: Exception, side: str) -> dict:
        """Turn an SDK exception into a result.

        Most SDK errors mean the order was refused before or by Polymarket,
        so nothing happened. Only network-type failures leave it unknown
        whether the order went through; those get checked against the wallet.
        """
        import polymarket as pm
        name = type(e).__name__
        detail = str(e).strip()[:200] or name
        logger.warning(f"{side} order error {name}: {detail}")
        side_word = "buyers" if side == "SELL" else "sellers"
        if isinstance(e, pm.InsufficientLiquidityError):
            return {"status": "rejected", "reason": f"not enough {side_word} within the price limit"}
        if isinstance(e, pm.InsufficientAllowanceError):
            return {"status": "rejected",
                    "reason": "trading permission missing for this market (approvals). Restart the bot to re-check them"}
        if isinstance(e, pm.RateLimitError):
            return {"status": "rejected", "reason": "Polymarket rate limit, try again shortly"}
        if isinstance(e, (pm.UserInputError, pm.SigningError, pm.RequestRejectedError)):
            return {"status": "rejected", "reason": f"Polymarket refused the order: {detail}"}
        # TransportError, TimeoutError, UnexpectedResponseError, anything else:
        # the order may have reached Polymarket, so confirm against the wallet.
        return {"status": "uncertain", "reason": f"{name}: {detail}"}

    async def buy(self, session, token, usd, max_price, book) -> dict:
        amount = math.floor(usd * 100) / 100
        try:
            resp = await self.client.place_market_order(
                asset_id=token, side="BUY", amount=f"{amount:.2f}",
                max_price=floor_tick(max_price, book["tick"]), order_type="FAK")
        except Exception as e:
            return self._error(e, "BUY")
        return self._result(resp)

    async def sell(self, session, token, shares, min_price, book) -> dict:
        qty = math.floor(shares * 100) / 100
        try:
            resp = await self.client.place_market_order(
                asset_id=token, side="SELL", shares=f"{qty:.2f}",
                min_price=ceil_tick(min_price, book["tick"]), order_type="FAK")
        except Exception as e:
            return self._error(e, "SELL")
        return self._result(resp)

    async def held(self, session, condition_id, token) -> float | None:
        return await fetch_held(session, self.wallet, condition_id, token)

    async def redeem(self, condition_id) -> bool:
        try:
            handle = await self.client.redeem_positions(condition_id=condition_id)
            await asyncio.wait_for(handle.wait(), timeout=120)
            self._cash = (0.0, 0.0)
            return True
        except Exception as e:
            logger.warning(f"Redeem failed for {condition_id[:12]}: {e}")
            return False

    async def close(self):
        if self.client is not None:
            try:
                await self.client.close()
            except Exception:
                pass


EXEC = LiveExecutor() if LIVE else PaperExecutor()

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


async def bankroll() -> float:
    return await EXEC.cash() + sum(p["cost"] for p in STATE["positions"].values())


def row_info(row: dict) -> dict:
    return {
        "title": row.get("title") or "Unknown market",
        "outcome": row.get("outcome") or "?",
        "condition_id": row.get("condition_id", ""),
        "slug": row.get("slug", ""),
        "event_slug": row.get("event_slug", ""),
    }


def market_url(info: dict) -> str:
    ev, mk = info.get("event_slug", ""), info.get("slug", "")
    if ev and mk and ev != mk:
        return f"https://polymarket.com/event/{ev}/{mk}"
    return f"https://polymarket.com/event/{ev or mk}"


def cents(p: float) -> str:
    return f"{p * 100:.1f}¢"


def money(x: float, sign=False) -> str:
    s = f"${abs(x):,.2f}"
    if sign:
        return ("+" if x >= 0 else "-") + s
    return ("-" if x < 0 else "") + s


def add_to_position(key, info, wallet, label, token, shares, cost):
    pos = STATE["positions"].setdefault(key, {
        **info, "wallet": wallet, "label": label, "token_id": token,
        "shares": 0.0, "cost": 0.0, "opened": int(time.time()),
    })
    pos["shares"] = round(pos["shares"] + shares, 2)
    pos["cost"] = round(pos["cost"] + cost, 4)
    pos["updated"] = int(time.time())
    return pos


def take_from_position(key, sold, proceeds):
    """Book a sale against a position. Returns (pnl, closed)."""
    pos = STATE["positions"][key]
    sold = min(sold, pos["shares"])
    cost_part = pos["cost"] * (sold / pos["shares"]) if pos["shares"] else 0.0
    pnl = proceeds - cost_part
    wallet_stats(pos["wallet"])["realized"] = round(
        wallet_stats(pos["wallet"])["realized"] + pnl, 4)
    pos["shares"] = round(pos["shares"] - sold, 2)
    pos["cost"] = round(pos["cost"] - cost_part, 4)
    closed = pos["shares"] < 0.01
    if closed:
        STATE["positions"].pop(key, None)
    return pnl, closed


# ---------------------------------------------------------------------------
# Copy logic
# ---------------------------------------------------------------------------


async def handle_buy(session, wallet, label, row, geo) -> str | None:
    token = str(row.get("token_id") or "")
    their_price = float(row.get("price") or 0)
    their_usd = float(row.get("usdc_size") or 0)
    info = row_info(row)
    key = f"{wallet}|{token}"
    stats = wallet_stats(wallet)
    title = html.escape(info["title"])
    outcome = html.escape(info["outcome"])

    def skip(reason):
        stats["skipped"] += 1
        STATE["pending_buys"].pop(key, None)
        add_history({"ts": int(time.time()), "wallet": label, "kind": "skip",
                     "side": "BUY", "title": info["title"],
                     "outcome": info["outcome"], "reason": reason})
        return f"⏭ <b>SKIPPED</b> BUY {outcome} — {reason}\n{title}"

    if geo["status"] in ("blocked", "close-only"):
        return skip(f"server location {geo['country']} can't open positions")
    if not token or their_price <= 0 or their_usd <= 0:
        return None
    if token in STATE["unconfirmed"]:
        return skip("still waiting to confirm the last order in this market")

    # Size: same % of portfolio as them
    their_value = await fetch_portfolio_value(session, wallet)
    if their_value <= 0:
        return skip("couldn't read their portfolio size")
    their_pct = min(1.0, their_usd / max(their_value, their_usd))
    cash = await EXEC.cash()
    roll = cash + sum(p["cost"] for p in STATE["positions"].values())
    want = min(their_pct * multiplier() * roll, roll * MAX_TRADE_PCT / 100)

    pending = STATE["pending_buys"].get(key)
    if pending and time.time() - pending["first_ts"] > PENDING_TTL:
        pending = None
    usd = want + (pending["usd"] if pending else 0.0)

    limits = [cash, roll * MAX_TRADE_PCT / 100]
    if LIVE:
        limits += [MAX_TRADE_USD, MAX_DAILY_USD - spent_today()]
    usd = min([usd] + limits)

    def save_up():
        # Too small to place yet: save it up until it reaches the minimum.
        STATE["pending_buys"][key] = {
            "usd": usd,
            "count": (pending.get("count", 1) if pending else 0) + 1,
            "first_ts": pending["first_ts"] if pending else int(time.time()),
        }
        return None

    if LIVE and MAX_DAILY_USD - spent_today() < 1:
        return skip(f"daily limit of {money(MAX_DAILY_USD)} reached")
    if cash < 1.0:
        return skip(f"only {money(cash)} cash left" if LIVE else "no pretend cash left")
    if usd < 0.01:
        return save_up()  # a fraction of a cent: just add it to the savings

    book = await fetch_book(session, token)
    if not book["asks"]:
        return skip("nobody selling")
    best_ask = book["asks"][0][0]
    max_price = min(0.99, their_price + chase())
    if best_ask > max_price + 1e-9:
        return skip(f"price moved {cents(their_price)} → {cents(best_ask)}")

    est_shares, _ = walk_asks(book["asks"], usd, max_price)
    if est_shares < book["min_shares"] or usd < 1.0:
        return save_up()

    saved_up = (pending.get("count", 1) + 1) if pending else 0
    STATE["pending_buys"].pop(key, None)
    fill = await EXEC.buy(session, token, usd, max_price, book)

    if fill["status"] == "rejected":
        return skip(fill["reason"])
    if fill["status"] in ("delayed", "uncertain"):
        STATE["unconfirmed"][token] = {
            "side": "BUY", "key": key, "info": info, "wallet": wallet, "label": label,
            "usd": usd, "price": max_price, "ts": int(time.time()),
            "before": sum(p["shares"] for k, p in STATE["positions"].items()
                          if p["token_id"] == token),
        }
        note = ("Polymarket delayed the match" if fill["status"] == "delayed"
                else f"no clear answer ({html.escape(fill.get('reason', ''))})")
        return (f"⏳ <b>BUY SENT</b> {outcome} · up to {money(usd)} @ ≤{cents(max_price)}\n"
                f"<b>{title}</b>\n{note}. Checking the wallet to confirm.")

    shares, cost = fill["shares"], fill["usd"]
    avg = cost / shares
    add_to_position(key, info, wallet, label, token, shares, cost)
    if LIVE:
        STATE["daily"]["spent"] = round(spent_today() + cost, 4)
    stats["copied"] += 1
    add_history({"ts": int(time.time()), "wallet": label, "kind": "buy",
                 "title": info["title"], "outcome": info["outcome"],
                 "shares": shares, "price": avg, "usd": cost})

    they = (f"They: {saved_up} small buys, last {money(their_usd)} @ {cents(their_price)}"
            if saved_up else
            f"They: {money(their_usd)} @ {cents(their_price)} "
            f"({their_pct * 100:.2f}% of their portfolio, you "
            f"{min(their_pct * multiplier(), MAX_TRADE_PCT / 100) * 100:.2f}% at {multiplier():g}×)")
    return (
        f"🟢 <b>BOUGHT</b> {outcome} @ {cents(avg)} · {money(cost)}\n"
        f"<b>{title}</b>\n"
        f"{they}\n"
        f"<a href=\"{market_url(info)}\">View market</a>"
    )


async def handle_sell(session, wallet, label, row) -> str | None:
    token = str(row.get("token_id") or "")
    key = f"{wallet}|{token}"
    STATE["pending_buys"].pop(key, None)  # they're selling: drop saved-up buys
    pos = STATE["positions"].get(key)
    if not pos:
        return None  # we never copied this one

    their_shares = float(row.get("size") or 0)
    their_price = float(row.get("price") or 0)
    stats = wallet_stats(wallet)
    title = html.escape(pos["title"])
    outcome = html.escape(pos["outcome"])

    if token in STATE["unconfirmed"]:
        return (f"⏳ <b>SELL WAITING</b> {outcome} — the last order here isn't "
                f"confirmed yet, so this sell is on hold. Check /status.\n{title}")

    remaining = await fetch_held(session, wallet, pos["condition_id"], token)
    before = remaining + their_shares
    frac = 1.0 if before <= 0 or remaining < 0.01 else their_shares / before
    full_exit = frac >= 0.95

    # Never try to sell more than the wallet really holds. Right after a buy
    # Polymarket's position feed can lag, so a zero there is only trusted
    # once the position is a couple of minutes old.
    actual = await EXEC.held(session, pos["condition_id"], token)
    if actual is not None and actual <= 0.01 and time.time() - pos.get("updated", 0) < 120:
        actual = None
    if actual is not None and actual < pos["shares"] - 0.01:
        pos["shares"] = round(max(actual, 0.0), 2)
        if pos["shares"] < 0.01:
            STATE["positions"].pop(key, None)
            return (f"⚠️ The copy wallet no longer holds {outcome} here "
                    f"(sold or redeemed outside the bot).\n{title}")

    book = await fetch_book(session, token)
    want = pos["shares"] if full_exit else pos["shares"] * frac
    want += STATE["pending_sells"].pop(key, 0.0)
    want = min(round(want, 2), pos["shares"])
    dust_exit = False
    if pos["shares"] - want < book["min_shares"]:
        dust_exit = not full_exit and want < pos["shares"]
        want = pos["shares"]  # don't leave unsellable dust behind
    elif want < book["min_shares"]:
        STATE["pending_sells"][key] = want
        return None

    min_price = max(0.001, their_price - SELL_SLIPPAGE)
    # Only offer what buyers within the price floor will actually take.
    requested = want
    takeable, _ = walk_bids(book["bids"], want, min_price)
    if takeable >= want - 0.01:
        fill = await EXEC.sell(session, token, want, min_price, book)
    elif takeable >= book["min_shares"]:
        want = math.floor(takeable * 100) / 100   # sell what buyers will take
        fill = await EXEC.sell(session, token, want, min_price, book)
    else:
        fill = {"status": "rejected",
                "reason": f"not enough buyers at {cents(min_price)} or better"}

    if fill["status"] == "rejected":
        stats["skipped"] += 1
        best_bid = book["bids"][0][0] if book["bids"] else 0
        add_history({"ts": int(time.time()), "wallet": label, "kind": "skip",
                     "side": "SELL", "title": pos["title"],
                     "outcome": pos["outcome"], "reason": fill["reason"]})
        return (f"⚠️ <b>COULDN'T SELL</b> {outcome} — {html.escape(fill['reason'])}. "
                f"Best bid {cents(best_bid)}, they sold at {cents(their_price)}, "
                f"floor {cents(min_price)}. Still holding; it'll try again on their "
                f"next sell, or sell it yourself on polymarket.com.\n{title}")
    if fill["status"] in ("delayed", "uncertain"):
        STATE["unconfirmed"][token] = {
            "side": "SELL", "key": key, "wallet": wallet, "label": label,
            "price": min_price, "ts": int(time.time()),
            "before": pos["shares"],
        }
        note = ("Polymarket delayed the match" if fill["status"] == "delayed"
                else f"no clear answer ({html.escape(fill.get('reason', ''))})")
        return (f"⏳ <b>SELL SENT</b> {outcome} · {want:g} sh @ ≥{cents(min_price)}\n"
                f"<b>{title}</b>\n{note}. Checking the wallet to confirm.")

    sold, proceeds = fill["shares"], fill["usd"]
    pnl, closed = take_from_position(key, sold, proceeds)
    add_history({"ts": int(time.time()), "wallet": label, "kind": "sell",
                 "title": pos["title"], "outcome": pos["outcome"],
                 "shares": sold, "price": proceeds / sold, "usd": proceeds,
                 "pnl": pnl})

    if closed:
        emoji, verb = "🏁", "EXITED"
    elif sold < requested - 0.01:
        emoji, verb = "🔴", f"SOLD {sold:g} sh (they sold {frac * 100:.0f}%)"
    else:
        emoji, verb = "🔴", f"SOLD {frac * 100:.0f}%"
    partial = ("" if sold >= requested - 0.01 else
               f"\nOnly {sold:g} of {requested:g} shares sold: not enough buyers at "
               f"{cents(min_price)} or better. The rest is still held")
    if closed and dust_exit:
        partial += (f"\nThey sold {frac * 100:.0f}%; what was left would be below "
                    "the minimum order, so all of it went")
    return (
        f"{emoji} <b>{verb}</b> {outcome} @ {cents(proceeds / sold)} · "
        f"{money(proceeds)} · P&L {money(pnl, sign=True)}{partial}\n"
        f"<b>{title}</b>"
    )


def header(label: str) -> str:
    return (f"💸 <b>{html.escape(label)}</b> · LIVE copy" if LIVE
            else f"📋 <b>{html.escape(label)}</b> · paper copy")


async def poll_targets(context: ContextTypes.DEFAULT_TYPE):
    if STATE["paused"] or not targets() or not EXEC.ready:
        return
    now = int(time.time())
    changed = False

    async with aiohttp.ClientSession() as session:
        geo = await check_location(session)  # checked once at startup
        for wallet, label in list(targets().items()):
            if wallet not in STATE["last_seen"]:
                STATE["last_seen"][wallet] = now  # only copy from now on
                changed = True
                continue
            try:
                rows = await fetch_trades(session, wallet, STATE["last_seen"][wallet])
            except Exception as e:
                logger.warning(f"Activity fetch failed for {label}: {e}")
                continue

            blocks = []
            for row in rows:
                ts = int(row.get("timestamp") or 0)
                seen_key = "|".join(str(row.get(k, "")) for k in (
                    "transaction_hash", "token_id", "side", "size", "price"))
                if seen_key in STATE["seen"]:
                    continue
                STATE["seen"][seen_key] = ts
                STATE["last_seen"][wallet] = max(STATE["last_seen"][wallet], ts)
                changed = True
                if now - ts > MAX_TRADE_AGE:
                    continue
                try:
                    side = str(row.get("side") or "").upper()
                    if side == "BUY":
                        block = await handle_buy(session, wallet, label, row, geo)
                    elif side == "SELL":
                        block = await handle_sell(session, wallet, label, row)
                    else:
                        block = None
                except Exception as e:
                    logger.error(f"Copy error ({label}): {e}")
                    block = f"⚠️ Error copying a trade: {html.escape(str(e)[:150])}"
                if block:
                    blocks.append(block)
                save_state(STATE)  # after every trade, in case of a crash

            if blocks:
                await send_blocks(context, header(label), blocks)

    cutoff = now - SEEN_TTL
    STATE["seen"] = {k: v for k, v in STATE["seen"].items() if v >= cutoff}
    if changed:
        save_state(STATE)


async def confirm_orders(context: ContextTypes.DEFAULT_TYPE):
    """Live: settle orders whose outcome wasn't known when they were sent."""
    if not STATE["unconfirmed"] or not EXEC.ready:
        return
    lines = []
    now = int(time.time())
    async with aiohttp.ClientSession() as session:
        for token, u in list(STATE["unconfirmed"].items()):
            if now - u["ts"] < 20:
                continue  # give the indexer a moment
            info = u.get("info") or STATE["positions"].get(u["key"], {})
            cid = info.get("condition_id", "")
            try:
                actual = await EXEC.held(session, cid, token)
            except Exception as e:
                logger.warning(f"Confirm check failed: {e}")
                continue
            if actual is None:
                STATE["unconfirmed"].pop(token, None)
                continue
            title = html.escape(info.get("title", ""))
            outcome = html.escape(info.get("outcome", ""))
            diff = actual - u["before"]
            if u["side"] == "BUY" and diff > 0.01:
                cost = min(u["usd"], diff * u["price"])
                add_to_position(u["key"], u["info"], u["wallet"], u["label"],
                                token, diff, cost)
                STATE["daily"]["spent"] = round(spent_today() + cost, 4)
                wallet_stats(u["wallet"])["copied"] += 1
                add_history({"ts": now, "wallet": u["label"], "kind": "buy",
                             "title": info["title"], "outcome": info["outcome"],
                             "shares": diff, "price": cost / diff, "usd": cost})
                lines.append(f"✅ <b>CONFIRMED BUY</b> {outcome} · {diff:g} sh "
                             f"(about {money(cost)}) [{html.escape(u['label'])}]\n{title}")
                STATE["unconfirmed"].pop(token, None)
            elif u["side"] == "SELL" and diff < -0.01 and u["key"] in STATE["positions"]:
                sold = -diff
                pnl, _ = take_from_position(u["key"], sold, sold * u["price"])
                add_history({"ts": now, "wallet": u["label"], "kind": "sell",
                             "title": info.get("title", ""), "outcome": info.get("outcome", ""),
                             "shares": sold, "price": u["price"], "usd": sold * u["price"],
                             "pnl": pnl})
                lines.append(f"✅ <b>CONFIRMED SELL</b> {outcome} · {sold:g} sh, "
                             f"P&L about {money(pnl, sign=True)} [{html.escape(u['label'])}]\n{title}")
                STATE["unconfirmed"].pop(token, None)
            elif now - u["ts"] > UNCONFIRMED_TTL:
                what = "buy" if u["side"] == "BUY" else "sell"
                lines.append(f"⚠️ The {what} in {outcome} didn't go through: nothing "
                             f"changed in the wallet after 10 minutes. "
                             + ("It'll try again on their next sell." if what == "sell" else "")
                             + f"\n{title}")
                STATE["unconfirmed"].pop(token, None)
    if lines:
        save_state(STATE)
        await send_blocks(context, "💸 <b>Copy bot</b> · order checks", lines)


async def settle_resolved(context: ContextTypes.DEFAULT_TYPE):
    """Close out positions in markets that have resolved."""
    if not STATE["positions"] or not EXEC.ready:
        return
    lines = []
    async with aiohttp.ClientSession() as session:
        for key, pos in list(STATE["positions"].items()):
            try:
                final = await fetch_resolution(session, pos["condition_id"], pos["outcome"])
            except Exception as e:
                logger.warning(f"Resolution check failed: {e}")
                continue
            if final is None:
                continue
            payout = pos["shares"] * final
            pnl = payout - pos["cost"]
            if not LIVE:
                STATE["cash"] = round(STATE["cash"] + payout, 4)
            note = ""
            if LIVE and final == 1.0:
                ok = await EXEC.redeem(pos["condition_id"])
                note = ("\nWinnings redeemed to cash." if ok else
                        "\n⚠️ Couldn't redeem automatically. Redeem it on polymarket.com.")
            wallet_stats(pos["wallet"])["realized"] = round(
                wallet_stats(pos["wallet"])["realized"] + pnl, 4)
            STATE["positions"].pop(key, None)
            add_history({"ts": int(time.time()), "wallet": pos["label"],
                         "kind": "resolved", "title": pos["title"],
                         "outcome": pos["outcome"], "usd": payout, "pnl": pnl})
            result = "won ✅" if final == 1.0 else "lost ❌"
            lines.append(
                f"🏁 <b>RESOLVED</b> {html.escape(pos['outcome'])} {result} · "
                f"P&L {money(pnl, sign=True)} [{html.escape(pos['label'])}]\n"
                f"{html.escape(pos['title'])}{note}")
    if lines:
        save_state(STATE)
        await send_blocks(context, "📋 <b>Copy bot</b> · market results", lines)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------


async def send_blocks(context, header_text, blocks):
    separator = "\n\n─────────────────\n\n"
    text = f"{header_text}\n\n" + separator.join(blocks)
    chunks = [text] if len(text) <= 4096 else [f"{header_text}\n\n{b}" for b in blocks]
    for chunk in chunks:
        try:
            await context.bot.send_message(
                chat_id=TELEGRAM_CHAT_ID, text=chunk, parse_mode="HTML",
                disable_web_page_preview=True)
        except Exception as e:
            logger.error(f"Telegram send failed: {e}")


async def live_value(session) -> tuple[float, dict]:
    """Live: market value of everything in the copy wallet, and price by token."""
    total, prices = 0.0, {}
    for row in await fetch_wallet_positions(session, EXEC.wallet):
        total += float(row.get("current_value") or 0)
        prices[str(row.get("token_id"))] = float(row.get("current_price") or 0)
    return total, prices


async def build_status() -> str:
    async with aiohttp.ClientSession() as session:
        geo = await check_location(session)
        if LIVE and not EXEC.ready:
            return (f"💸 <b>Copy bot — LIVE mode</b>\n⛔ Not trading: {html.escape(EXEC.problem)}\n"
                    f"Server location: {geo['country'] or '?'} ({geo['status']})")
        live_prices, wallet_value = {}, None
        if LIVE:
            try:
                wallet_value, live_prices = await live_value(session)
            except Exception as e:
                logger.warning(f"Live value failed: {e}")

        pos_lines, pos_value = [], 0.0
        for i, pos in enumerate(STATE["positions"].values(), 1):
            if LIVE and pos["token_id"] in live_prices:
                bid = live_prices[pos["token_id"]]
            else:
                try:
                    book = await fetch_book(session, pos["token_id"])
                    bid = book["bids"][0][0] if book["bids"] else 0.0
                except Exception:
                    bid = pos["cost"] / pos["shares"] if pos["shares"] else 0.0
            value = pos["shares"] * bid
            pos_value += value
            entry = pos["cost"] / pos["shares"] if pos["shares"] else 0
            pnl = value - pos["cost"]
            dot = "🟢" if pnl >= 0 else "🔴"
            pos_lines.append(
                f"{i}. {html.escape(pos['title'][:60])}\n"
                f"   {html.escape(pos['outcome'])} · {pos['shares']:g} sh · "
                f"{cents(entry)} → {cents(bid)} {dot} {money(pnl, sign=True)} "
                f"[{html.escape(pos['label'])}]")
        cash = await EXEC.cash(fresh=True)

    if LIVE and wallet_value is not None:
        pos_value = wallet_value
    total = cash + pos_value
    start = STATE["start_budget"] or total or 1.0
    change = total - start
    started = datetime.datetime.fromtimestamp(STATE["started_at"], LOCAL_TZ)
    days = max(1, (time.time() - STATE["started_at"]) / 86400)
    geo_icon = {"allowed": "✅", "close-only": "⚠️", "blocked": "⛔"}.get(geo["status"], "❓")

    lines = [
        ("💸 <b>Copy bot — LIVE mode</b>" if LIVE else "📋 <b>Copy bot — PAPER mode</b>")
        + (" (paused ⏸)" if STATE["paused"] else ""),
        f"Server location: {geo['country'] or '?'} {geo_icon} {geo['status']}",
        f"Running since {started:%d %b} ({days:.0f}d)",
    ]
    if LIVE:
        lines.append(f"Wallet: <code>{html.escape(EXEC.wallet)}</code>")
    lines += [
        "",
        f"{'Started with' if LIVE else 'Budget'} {money(start)} → <b>{money(total)}</b> "
        f"({money(change, sign=True)}, {change / start * 100:+.1f}%)",
        f"Cash {money(cash)} · Positions {money(pos_value)}"
        + ("" if LIVE else " (at best bid)"),
    ]
    if LIVE:
        lines.append(f"Today's buys {money(spent_today())} of {money(MAX_DAILY_USD)} · "
                     f"max {money(MAX_TRADE_USD)} per trade")
    lines.append(f"Size: {multiplier():g}× their % (max {MAX_TRADE_PCT:g}% per trade) · "
                 f"skip buys {chase() * 100:g}¢+ worse than theirs")
    lines.append("")
    for wallet, label in targets().items():
        s = wallet_stats(wallet)
        lines.append(f"{html.escape(label)}: {s['copied']} copied, "
                     f"{s['skipped']} skipped, realized {money(s['realized'], sign=True)}")
    waiting = len(STATE["pending_buys"])
    if waiting:
        lines.append(f"⏳ {waiting} small buy(s) saving up to the minimum order size")
    if STATE["unconfirmed"]:
        lines.append(f"⏳ {len(STATE['unconfirmed'])} order(s) waiting to be confirmed")
    if pos_lines:
        lines += ["", "<b>Open positions</b>"] + pos_lines
    else:
        lines += ["", "No open positions yet."]
    return "\n".join(lines)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = await build_status()
    await update.message.reply_text(text, parse_mode="HTML",
                                    disable_web_page_preview=True)


async def cmd_trades(update: Update, context: ContextTypes.DEFAULT_TYPE):
    recent = STATE["history"][-15:]
    if not recent:
        await update.message.reply_text("No trades yet.")
        return
    icons = {"buy": "🟢", "sell": "🔴", "skip": "⏭", "resolved": "🏁"}
    lines = ["<b>Last trades</b>"]
    for h in reversed(recent):
        t = datetime.datetime.fromtimestamp(h["ts"], LOCAL_TZ).strftime("%d %b %H:%M")
        what = html.escape(f"{h['outcome']} · {h['title'][:45]}")
        if h["kind"] == "skip":
            detail = f"skipped {h.get('side', '')}: {html.escape(h['reason'])}"
        elif h["kind"] in ("sell", "resolved"):
            detail = f"{money(h['usd'])} · P&L {money(h.get('pnl', 0), sign=True)}"
        else:
            detail = f"{money(h['usd'])} @ {cents(h['price'])}"
        lines.append(f"{icons.get(h['kind'], '•')} {t} [{html.escape(h['wallet'])}] "
                     f"{what}\n   {detail}")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE["paused"] = True
    save_state(STATE)
    await update.message.reply_text("⏸ Paused. Trades made while paused won't be copied. /resume to restart.")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if LIVE and not EXEC.ready:
        await update.message.reply_text(f"⛔ Can't start: {EXEC.problem}")
        return
    STATE["paused"] = False
    STATE["armed_once"] = True
    now = int(time.time())
    for wallet in targets():
        STATE["last_seen"][wallet] = now  # don't copy what happened while paused
    save_state(STATE)
    if LIVE:
        cash = await EXEC.cash(fresh=True)
        await update.message.reply_text(
            f"▶️ Copying with REAL money from now.\n"
            f"Cash {money(cash)} · max {money(MAX_TRADE_USD)} per trade · "
            f"max {money(MAX_DAILY_USD)} per day.\n/pause stops it at any time.")
    else:
        await update.message.reply_text("▶️ Resumed. Copying new trades from now.")


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if LIVE:
        await update.message.reply_text(
            "Reset is for paper mode only. In live mode the money is real; "
            "use /pause to stop copying.")
        return
    if not context.args or context.args[0].lower() != "confirm":
        await update.message.reply_text(
            "This wipes the paper results and starts again with "
            f"{money(COPY_BUDGET)}. Send /reset confirm to do it.")
        return
    global STATE
    kept = {"targets": targets(), "targets_seeded": True, "multiplier": multiplier(),
            "chase_cents": chase() * 100,
            "removed_defaults": STATE.get("removed_defaults") or []}
    STATE = new_state()
    STATE.update(kept)
    save_state(STATE)
    await update.message.reply_text(f"🔄 Paper account reset to {money(COPY_BUDGET)}.")


def short_address(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}"


async def resolve_name(session, address: str) -> str:
    """The wallet's Polymarket name (or pseudonym), like Wallet Watch shows."""
    lookups = [(POSITIONS_URL, {"user": address, "limit": 1}),
               (ACTIVITY_URL, {"user": address, "limit": 1})]
    for url, params in lookups:
        try:
            body = await get_json(session, url, params)
        except Exception as e:
            logger.warning(f"Name lookup failed ({url}): {e}")
            continue
        for row in (body.get("data") or []) if isinstance(body, dict) else []:
            if isinstance(row, dict):
                name = str(row.get("name") or row.get("pseudonym") or "").strip()
                if name and not ADDRESS_RE.fullmatch(name):
                    return name
    return short_address(address)


def find_target(arg: str):
    """Match /remove's argument to a wallet: list number, name or address."""
    items = list(targets().items())
    if arg.isdigit() and 1 <= int(arg) <= len(items):
        return items[int(arg) - 1][0]
    for address, label in items:
        if arg.lower() in (address, label.lower()):
            return address
    found = ADDRESS_RE.search(arg)
    if found and found.group(0).lower() in targets():
        return found.group(0).lower()
    return None


def targets_list() -> str:
    if not targets():
        return "Not copying anyone yet. Send /add followed by a wallet address."
    lines = ["<b>Copying</b>"]
    for i, (address, label) in enumerate(targets().items(), 1):
        holding = sum(1 for p in STATE["positions"].values() if p["wallet"] == address)
        extra = f" · {holding} open position(s)" if holding else ""
        lines.append(f"{i}. {html.escape(label)} — <code>{address}</code>{extra}")
    return "\n".join(lines)


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = " ".join(context.args or [])
    found = ADDRESS_RE.search(text)
    if not found:
        await update.message.reply_text(
            "Send /add with the wallet address, e.g.\n/add 0x60a9…5a71 (the full "
            "42-character address). A Polymarket profile link with the address in "
            "it works too.")
        return
    address = found.group(0).lower()
    if address in targets():
        await update.message.reply_text(f"Already copying {targets()[address]}.")
        return
    custom = text.replace(found.group(0), "").strip()
    if custom.startswith("http") or "/" in custom:
        custom = ""  # it was a link, not a name
    async with aiohttp.ClientSession() as session:
        name = custom or await resolve_name(session, address)
    targets()[address] = name
    if address in (STATE.get("removed_defaults") or []):
        STATE["removed_defaults"].remove(address)
    STATE["last_seen"][address] = int(time.time())  # copy from now on
    save_state(STATE)
    note = "" if name != short_address(address) else \
        "\n(Couldn't find a Polymarket name, so it's shown by address.)"
    await update.message.reply_text(
        f"✅ Now copying <b>{html.escape(name)}</b> (<code>{address}</code>).\n"
        f"Only their trades from now on are copied.{note}", parse_mode="HTML")


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = " ".join(context.args or []).strip()
    if not arg:
        await update.message.reply_text(
            targets_list() + "\n\nSend /remove with the number, e.g. /remove 2",
            parse_mode="HTML")
        return
    address = find_target(arg)
    if not address:
        await update.message.reply_text("No match. Send /targets to see the list.")
        return
    name = targets().pop(address)
    if address in DEFAULT_TARGETS:
        STATE.setdefault("removed_defaults", []).append(address)
    STATE["last_seen"].pop(address, None)
    STATE["pending_buys"] = {k: v for k, v in STATE["pending_buys"].items()
                             if not k.startswith(address + "|")}
    save_state(STATE)
    holding = [p for p in STATE["positions"].values() if p["wallet"] == address]
    msg = f"🗑 Stopped copying {html.escape(name)}."
    if holding:
        msg += (f"\nYou still hold {len(holding)} position(s) copied from them. "
                "The bot won't mirror their sells any more, but resolved markets "
                "still pay out. Sell on polymarket.com if you want out sooner.")
    await update.message.reply_text(msg, parse_mode="HTML")


def multiplier_example(m: float) -> str:
    their = 0.01  # a bet of 1% of their portfolio
    yours = min(their * m, MAX_TRADE_PCT / 100)
    return (f"A bet of 1% of their portfolio becomes {yours * 100:.1f}% of yours "
            f"(about {money(yours * COPY_BUDGET)} per {money(COPY_BUDGET)}).")


async def cmd_multiplier(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lo, hi = MULTIPLIER_RANGE
    if not context.args:
        await update.message.reply_text(
            f"Multiplier is {multiplier():g}×. {multiplier_example(multiplier())}\n"
            f"Change it with e.g. /multiplier 3 (between {lo:g} and {hi:g}).")
        return
    try:
        value = float(context.args[0].replace("x", "").replace("×", "").replace(",", "."))
    except ValueError:
        value = -1
    if not lo <= value <= hi:
        await update.message.reply_text(f"Send a number between {lo:g} and {hi:g}, e.g. /multiplier 3")
        return
    old = multiplier()
    STATE["multiplier"] = value
    save_state(STATE)
    await update.message.reply_text(
        f"✅ Multiplier {old:g}× → {value:g}×. {multiplier_example(value)}\n"
        f"Every trade is still capped at {MAX_TRADE_PCT:g}% of your money"
        + (f", {money(MAX_TRADE_USD)} per trade and {money(MAX_DAILY_USD)} per day." if LIVE else "."))


async def cmd_chase(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lo, hi = CHASE_RANGE
    if not context.args:
        await update.message.reply_text(
            f"Price-move limit is {chase() * 100:g}¢: a buy is skipped if the best "
            f"price is more than {chase() * 100:g}¢ above what they paid.\n"
            f"Change it with e.g. /chase 6 (between {lo:g} and {hi:g}).")
        return
    try:
        value = float(context.args[0].lower().rstrip("c¢").replace(",", "."))
    except ValueError:
        value = -1
    if not lo <= value <= hi:
        await update.message.reply_text(f"Send a number of cents between {lo:g} and {hi:g}, e.g. /chase 6")
        return
    old = chase() * 100
    STATE["chase_cents"] = value
    save_state(STATE)
    await update.message.reply_text(
        f"✅ Price-move limit {old:g}¢ → {value:g}¢. If they buy at 50¢, the bot "
        f"copies up to {min(99, 50 + value):g}¢ and skips above that.")


async def cmd_targets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(targets_list(), parse_mode="HTML")


def command_list() -> list[tuple[str, str]]:
    """Every command with a short description: used by /commands and the / menu."""
    cmds = [
        ("commands", "list all commands"),
        ("status", "money, P&L, open positions"),
        ("trades", "last 15 copied or skipped trades"),
        ("add", "start copying a wallet: /add 0x…"),
        ("remove", "stop copying a wallet"),
        ("targets", "wallets being copied"),
        ("multiplier", "bet N× their %: /multiplier 3"),
        ("chase", "skip buys this many ¢ worse: /chase 6"),
        ("pause", "stop copying"),
        ("resume", "start copying again"),
    ]
    if not LIVE:
        cmds.append(("reset", "wipe paper results and start over"))
    return cmds


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = [f"<b>Copytrader commands</b> ({MODE.lower()} mode)", ""]
    lines += [f"/{name} — {html.escape(desc)}" for name, desc in command_list()]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def daily_summary(context: ContextTypes.DEFAULT_TYPE):
    text = await build_status()
    await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text="🌙 Daily summary\n\n" + text,
                                   parse_mode="HTML", disable_web_page_preview=True)


async def on_startup(app: Application):
    async with aiohttp.ClientSession() as session:
        geo = await check_location(session)
        notes = []
        if LIVE:
            try:
                notes = await EXEC.start()
            except Exception as e:
                EXEC.ready = False
                EXEC.problem = f"setup failed: {str(e)[:200]}"
        wallet_value = 0.0
        if LIVE and EXEC.ready:
            try:
                wallet_value, _ = await live_value(session)
            except Exception as e:
                logger.warning(f"Live value failed: {e}")

    names = ", ".join(targets().values()) or "nobody yet. Send /add 0x… to add a wallet"
    lines = [f"{'💸' if LIVE else '📋'} Copy bot started — {MODE} mode",
             f"Watching: {names}",
             f"Server location: {geo['country']} ({geo['status']})"]

    if LIVE:
        if not EXEC.ready:
            STATE["paused"] = True
            lines.append(f"\n⛔ Not trading: {EXEC.problem}")
        else:
            cash = await EXEC.cash(fresh=True)
            if STATE["start_budget"] is None:
                STATE["start_budget"] = round(cash + wallet_value, 2)
            lines += [f"Wallet: {EXEC.wallet}",
                      f"Cash {money(cash)} · positions {money(wallet_value)}",
                      f"Size: {multiplier():g}× their % of portfolio",
                      f"Limits: {MAX_TRADE_PCT:g}% of bankroll and {money(MAX_TRADE_USD)} "
                      f"per trade, {money(MAX_DAILY_USD)} per day, skip if the price "
                      f"is more than {chase() * 100:g}¢ worse than theirs"]
            if not STATE["armed_once"]:
                STATE["paused"] = True
            lines.append("\n⏸ Paused. Send /resume to start copying with real money."
                         if STATE["paused"] else "\n▶️ Copying.")
        lines += [f"• {n}" for n in notes]
    else:
        lines.append(f"Budget: {money(STATE['cash'])} cash · {multiplier():g}× their % · "
                     f"max {MAX_TRADE_PCT:g}% per trade")

    if geo["status"] != "allowed":
        lines.append("\n⚠️ Polymarket doesn't allow opening positions from this "
                     "server's location. Move the service to Railway's Amsterdam "
                     "region (EU West). Buys will be skipped until then.")
    save_state(STATE)
    try:
        # Fills Telegram's "/" menu, so commands show up as you type.
        await app.bot.set_my_commands([BotCommand(n, d) for n, d in command_list()])
    except Exception as e:
        logger.warning(f"Couldn't set the command menu: {e}")
    try:
        await app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text="\n".join(lines))
    except Exception as e:
        logger.error(f"Startup message failed: {e}")


async def on_shutdown(app: Application):
    await EXEC.close()


def main():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise SystemExit("Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID")


    app = (Application.builder().token(TELEGRAM_TOKEN)
           .post_init(on_startup).post_shutdown(on_shutdown).build())
    # Only your own chat can command the bot; anyone else is ignored.
    owner = filters.Chat(chat_id=int(TELEGRAM_CHAT_ID))
    for names, handler in [
        ("add", cmd_add), ("remove", cmd_remove), ("targets", cmd_targets),
        ("multiplier", cmd_multiplier), ("chase", cmd_chase),
        ("status", cmd_status), ("trades", cmd_trades), ("pause", cmd_pause),
        ("resume", cmd_resume), ("reset", cmd_reset), (["commands", "help", "start"], cmd_help),
    ]:
        app.add_handler(CommandHandler(names, handler, filters=owner))

    jq = app.job_queue
    jq.run_repeating(poll_targets, interval=POLL_SECONDS, first=10)
    jq.run_repeating(settle_resolved, interval=900, first=60)
    if LIVE:
        jq.run_repeating(confirm_orders, interval=30, first=30)
    jq.run_daily(daily_summary, time=datetime.time(21, 0, tzinfo=LOCAL_TZ))

    logger.info(f"Copy bot running: {len(targets())} target(s), {MODE} mode")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
