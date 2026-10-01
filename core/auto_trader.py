"""
FOMO Copy Trading Bot — Elite Trader Copy Engine
Uses the FOMO Family API (fomoapi.io) to:
1. Pull the leaderboard — find top profitable traders on fomo.family
2. Monitor their trades in real-time via the alerts WebSocket
3. Copy their buys with proper risk management
4. Track performance and only keep copying winners

API: https://api.fomoapi.io
Free tier: 250,000 credits/month
"""

import logging
import asyncio
import json
import aiohttp
from datetime import datetime, timezone, timedelta

from database.db import Database
from core.market_data import MarketData
from core.token_checker import TokenChecker
from core.risk_manager import RiskManager
from core.paper_trader import PaperTrader
from config import settings

logger = logging.getLogger(__name__)

FOMO_API = "https://api.fomoapi.io"
FOMO_WS = "wss://api.fomoapi.io/ws/alerts"
# Free demo key from fomoapi.io homepage — get your own at fomoapi.io/dashboard
FOMO_API_KEY = getattr(settings, "FOMO_API_KEY", "") or "fapi_94b6ee2400a462a2304dacdb14b256af4e5cac8502533b11e7304bcccde3eb1f"

LEADERBOARD_WINDOWS = ["all", "30d", "7d", "24h"]

# Permanent VIP whale handles from fomo.family 'ALL' leaderboard
VIP_WHALES = [
    {"handle": "unipcs", "display_name": "unipcs", "pnl": 10600000, "trades": 350, "followers": 2500},
    {"handle": "pointfarmcap", "display_name": "pointfarmcap", "pnl": 7100000, "trades": 250, "followers": 1800},
    {"handle": "The__Solstice", "display_name": "The__Solstice", "pnl": 5100000, "trades": 200, "followers": 1400},
    {"handle": "RareDualJay", "display_name": "RareDualJay", "pnl": 3400000, "trades": 180, "followers": 900},
    {"handle": "pricedin", "display_name": "pricedin", "pnl": 2800000, "trades": 160, "followers": 850},
    {"handle": "RunningClam", "display_name": "RunningClam", "pnl": 2200000, "trades": 140, "followers": 700},
]


class AutoTrader:
    """
    FOMO Elite Trader Copy Trading Engine.
    
    Connects to fomo.family's data API to find and copy the best traders.
    Uses both REST (leaderboard + trades) and WebSocket (real-time alerts).
    """

    def __init__(self, db: Database, market_data: MarketData, token_checker: TokenChecker,
                 risk_manager: RiskManager, paper_trader: PaperTrader):
        self.db = db
        self.market_data = market_data
        self.token_checker = token_checker
        self.risk_manager = risk_manager
        self.paper_trader = paper_trader
        self._session = None

        # Elite traders from fomo.family leaderboard
        self._elite_traders = {}     # {handle: {pnl, trades, volume, ...}}
        self._known_trades = set()   # Set of trade IDs we've already seen
        self._traded_tokens = set()  # Tokens we've already paper-traded
        self._scan_count = 0
        self._ws_connected = False
        self._last_leaderboard_refresh = None
        self._notify_fn = None       # Set by main.py for Telegram notifications
        self._token_recent_buyers = {}  # {token_address: [{"handle": str, "timestamp": float}]}

    def _headers(self):
        return {"Authorization": f"Bearer {FOMO_API_KEY}", "Accept": "application/json"}

    async def _get_session(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(headers=self._headers())
        return self._session

    # ──────────────────────────────────────────────
    #  1. LEADERBOARD — Find elite traders
    # ──────────────────────────────────────────────

    async def refresh_leaderboard(self):
        """Fetch fomo.family leaderboard and identify elite traders."""
        logger.info("Fetching FOMO leaderboard...")
        session = await self._get_session()
        all_traders = {}

        for window in LEADERBOARD_WINDOWS:
            try:
                url = f"{FOMO_API}/v2/leaderboard/{window}"
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        logger.warning("Leaderboard %s: HTTP %d - %s", window, resp.status, body[:200])
                        continue

                    data = await resp.json()
                    traders = data.get("traders", [])

                    if not isinstance(traders, list):
                        logger.warning("Leaderboard %s: unexpected format: %s", window, type(traders))
                        continue

                    for t in traders:
                        handle = t.get("handle", "")
                        if not handle:
                            continue

                        pnl = float(t.get("pnlUsd", 0) or t.get("pnl", 0) or 0)
                        volume = float(t.get("volumeUsd", 0) or t.get("volume", 0) or 0)
                        trade_count = int(t.get("trades", 0) or 0)
                        followers = int(t.get("followers", 0) or 0)
                        display_name = t.get("displayName", "") or handle

                        # Wallets
                        wallets = t.get("wallets", {})
                        sol_wallet = wallets.get("solana", "") if isinstance(wallets, dict) else ""
                        evm_wallet = wallets.get("evm", "") if isinstance(wallets, dict) else ""

                        # Only track profitable traders with real activity
                        if pnl > 0 and trade_count >= 3:
                            if handle not in all_traders or all_traders[handle]["pnl"] < pnl:
                                all_traders[handle] = {
                                    "handle": handle,
                                    "display_name": display_name,
                                    "pnl": pnl,
                                    "volume": volume,
                                    "trades": trade_count,
                                    "followers": followers,
                                    "window": window,
                                    "sol_wallet": sol_wallet,
                                    "evm_wallet": evm_wallet,
                                    "avatar": t.get("avatar", ""),
                                }

                logger.info("Leaderboard %s: %d profitable traders", window, 
                           sum(1 for h, t in all_traders.items() if t["window"] == window))
                await asyncio.sleep(0.5)

            except Exception as e:
                logger.error("Leaderboard %s error: %s", window, e)

        # Guarantee VIP whales from all-time leaderboard are always tracked
        for vip in VIP_WHALES:
            h = vip["handle"]
            if h not in all_traders:
                all_traders[h] = {
                    "handle": h,
                    "display_name": vip["display_name"],
                    "pnl": vip["pnl"],
                    "volume": vip["pnl"] * 2,
                    "trades": vip["trades"],
                    "followers": vip["followers"],
                    "window": "all",
                    "sol_wallet": "",
                    "evm_wallet": "",
                    "avatar": "",
                }

        self._elite_traders = all_traders
        self._last_leaderboard_refresh = datetime.now(timezone.utc)

        # Log top 5
        sorted_traders = sorted(all_traders.values(), key=lambda t: t["pnl"], reverse=True)
        logger.info("Found %d elite traders on FOMO. Top 5:", len(sorted_traders))
        for i, t in enumerate(sorted_traders[:5], 1):
            logger.info("  #%d @%s | PnL: $%.0f | Trades: %d | Followers: %d",
                        i, t["handle"], t["pnl"], t["trades"], t["followers"])

        return len(all_traders)

    # ──────────────────────────────────────────────
    #  2. POLL TRADES — Check what elite traders are buying
    # ──────────────────────────────────────────────

    async def run_scan(self) -> list[dict]:
        """
        Main scan loop:
        1. Refresh leaderboard every 30 min
        2. Check recent trades of top traders
        3. Copy new buys that pass safety checks
        """
        self._scan_count += 1
        actions = []

        try:
            portfolio = await self.db.get_portfolio()
            if not portfolio:
                return actions

            open_trades = await self.db.get_open_trades()
            if settings.TRADING_MODE == "LIVE":
                open_trades = [t for t in open_trades if t.get("chain", "").lower() == "solana"]
            if len(open_trades) >= settings.MAX_OPEN_POSITIONS:
                return actions

            held_tokens = {t["token_address"] for t in open_trades}

            # Refresh leaderboard every 30 minutes
            now = datetime.now(timezone.utc)
            if (self._last_leaderboard_refresh is None or
                (now - self._last_leaderboard_refresh).total_seconds() > 1800):
                await self.refresh_leaderboard()

            if not self._elite_traders:
                logger.warning("No elite traders found on FOMO leaderboard")
                return actions

            # Sort traders: prioritize VIP whales first, then highest PnL
            vip_handles = {v["handle"] for v in VIP_WHALES}
            sorted_traders = sorted(
                self._elite_traders.values(),
                key=lambda t: (1 if t.get("handle") in vip_handles else 0, float(t.get("pnl", 0) or 0)),
                reverse=True
            )

            new_buys = []
            if self._elite_traders:
                # Scan top 10 traders (VIPs first), pulling both recent trades and active positions
                for trader in sorted_traders[:10]:
                    try:
                        buys = await self._fetch_trader_trades(trader)
                        new_buys.extend(buys)
                        await asyncio.sleep(0.5)

                        positions = await self._fetch_trader_positions(trader)
                        new_buys.extend(positions)
                        await asyncio.sleep(0.5)
                    except Exception as e:
                        logger.error("Error fetching data for @%s: %s", trader["handle"], e)

            # WHALE-ONLY MODE: Only copy trades from elite FOMO traders.
            # No DexScreener or external discovery — 100% whale copy trading.

            if not new_buys:
                logger.debug("Scan #%d: No new Solana buys from elite traders this cycle", self._scan_count)
                return actions

            logger.info("Scan #%d: Found %d candidate buys to evaluate!", self._scan_count, len(new_buys))

            # Copy the best ones
            for buy in new_buys:
                token_addr = buy["token_address"]
                if token_addr in held_tokens:
                    continue

                result = await self._copy_trade(buy, portfolio)
                if result:
                    actions.append(result)
                    held_tokens.add(token_addr)
                    portfolio = await self.db.get_portfolio()
                    open_trades = await self.db.get_open_trades()
                    if len(open_trades) >= settings.MAX_OPEN_POSITIONS:
                        break

        except Exception as e:
            logger.error("Scan error: %s", e, exc_info=True)

        return actions

    async def _scan_dexscreener_solana(self) -> list[dict]:
        """Fetch high-momentum, safe Solana tokens directly from DexScreener."""
        session = await self.market_data._get_session()
        candidates = []
        try:
            url = "https://api.dexscreener.com/token-boosts/top/v1"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status == 200:
                    data = await r.json()
                    for item in data:
                        if item.get("chainId") == "solana":
                            candidates.append(item.get("tokenAddress"))
        except Exception as e:
            logger.warning("DexScreener boosts error: %s", e)

        if not candidates:
            try:
                url_p = "https://api.dexscreener.com/token-profiles/latest/v1"
                async with session.get(url_p, timeout=aiohttp.ClientTimeout(total=8)) as r2:
                    if r2.status == 200:
                        data2 = await r2.json()
                        for item in data2:
                            if item.get("chainId") == "solana":
                                candidates.append(item.get("tokenAddress"))
            except Exception as e:
                logger.warning("DexScreener profiles error: %s", e)

        dex_buys = []
        for addr in candidates[:15]:
            if not addr:
                continue
            dex_buys.append({
                "token_address": addr,
                "token_symbol": "",
                "chain": "solana",
                "trader_handle": "DexScreener_Momentum",
                "trader_pnl": 50000,
                "trader_trades": 150,
                "trader_followers": 500,
                "trade_id": f"dex_{addr[:10]}",
                "amount_usd": 0,
            })
        return dex_buys

    async def _fetch_trader_trades(self, trader: dict) -> list[dict]:
        """Fetch recent trades for a fomo.family trader."""
        new_buys = []
        handle = trader["handle"]

        try:
            session = await self._get_session()
            url = f"{FOMO_API}/v2/users/{handle}/trades"

            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return []

                data = await resp.json()
                trades = data.get("trades", [])

                if not isinstance(trades, list):
                    return []

                for trade in trades[:35]:
                    trade_id = trade.get("tradeId", "")
                    status = trade.get("status", "")
                    token_info = trade.get("token", {})
                    token_addr = token_info.get("address", "")
                    token_symbol = token_info.get("symbol", "")
                    chain = trade.get("chain", "solana")

                    if not token_addr:
                        continue

                    if status != "open":
                        continue

                    trade_key = f"{handle}:{token_addr}:{trade_id}"
                    if trade_key in self._known_trades:
                        continue
                    self._known_trades.add(trade_key)

                    created_at = trade.get("createdAt", "")
                    if created_at:
                        try:
                            trade_time = datetime.fromisoformat(str(created_at).replace('Z', '+00:00'))
                            age = (datetime.now(timezone.utc) - trade_time).total_seconds()
                            if age > 86400:  # Allow trades from the last 24h
                                continue
                        except Exception:
                            pass

                    cost = float(trade.get("costBasisUsd", 0) or 0)

                    new_buys.append({
                        "token_address": token_addr,
                        "token_symbol": token_symbol,
                        "chain": chain if chain else "solana",
                        "trader_handle": handle,
                        "trader_pnl": trader["pnl"],
                        "trader_trades": trader["trades"],
                        "trader_followers": trader["followers"],
                        "trade_id": trade_id,
                        "amount_usd": cost,
                    })

                    logger.info(
                        "NEW BUY: @%s (PnL: $%.0f, %d followers) bought %s ($%.2f)",
                        handle, trader["pnl"], trader["followers"],
                        token_symbol or token_addr[:12], cost
                    )

        except Exception as e:
            logger.error("Fetch trades @%s: %s", handle, e)

        return new_buys

    async def _fetch_trader_positions(self, trader: dict) -> list[dict]:
        """Fetch active open positions for an elite trader from FOMO Family."""
        new_buys = []
        handle = trader["handle"]

        try:
            session = await self._get_session()
            url = f"{FOMO_API}/v2/users/{handle}/positions"

            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return []

                data = await resp.json()
                trades = data.get("trades", [])
                if not isinstance(trades, list):
                    return []

                for pos in trades:
                    trade_id = pos.get("tradeId", "")
                    status = pos.get("status", "")
                    token_info = pos.get("token", {})
                    token_addr = token_info.get("address", "")
                    token_symbol = token_info.get("symbol", "")
                    chain = pos.get("chain", "solana")

                    if not token_addr:
                        continue
                    if status != "open":
                        continue

                    # In LIVE mode, lock to Solana only
                    if settings.TRADING_MODE == "LIVE" and (chain or "").lower() != "solana":
                        continue

                    # Don't copy deeply submerged positions
                    unrealized_pnl = float(pos.get("unrealizedPnlUsd", 0) or 0)
                    if unrealized_pnl < -1000:
                        continue

                    trade_key = f"pos:{handle}:{token_addr}:{trade_id}"
                    if trade_key in self._known_trades:
                        continue
                    self._known_trades.add(trade_key)

                    cost = float(pos.get("costBasisUsd", 0) or 0)

                    new_buys.append({
                        "token_address": token_addr,
                        "token_symbol": token_symbol,
                        "chain": chain if chain else "solana",
                        "trader_handle": handle,
                        "trader_pnl": trader.get("pnl", 10000),
                        "trader_trades": trader.get("trades", 100),
                        "trader_followers": trader.get("followers", 50),
                        "trade_id": f"pos_{trade_id}",
                        "amount_usd": cost,
                    })

                    logger.info(
                        "WHALE POSITION: @%s holds %s ($%.2f, PnL: $%.2f)",
                        handle, token_symbol or token_addr[:12], cost, unrealized_pnl
                    )
        except Exception as e:
            logger.error("Fetch positions @%s: %s", handle, e)

        return new_buys

    # ──────────────────────────────────────────────
    #  3. WEBSOCKET — Real-time trade feed
    # ──────────────────────────────────────────────

    async def start_realtime_feed(self):
        """Connect to FOMO's WebSocket for real-time trade alerts."""
        while True:
            try:
                logger.info("Connecting to FOMO real-time feed...")
                session = await self._get_session()

                async with session.ws_connect(
                    FOMO_WS,
                    headers=self._headers(),
                    timeout=15,
                    heartbeat=30
                ) as ws:
                    self._ws_connected = True
                    logger.info("Connected to FOMO real-time alerts!")

                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await self._handle_ws_alert(msg.data)
                        elif msg.type == aiohttp.WSMsgType.ERROR:
                            logger.error("WebSocket error: %s", ws.exception())
                            break
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING):
                            break

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("WebSocket disconnected: %s. Reconnecting in 30s...", e)
                self._ws_connected = False
                await asyncio.sleep(30)

    async def _handle_ws_alert(self, raw: str):
        """Process a real-time alert from the FOMO WebSocket."""
        try:
            alert = json.loads(raw)

            # Extract alert type
            alert_type = (alert.get("type", "") or alert.get("action", "")).lower()

            # Only process buy alerts
            if alert_type not in ("buy", "swap", "trade", "alert", ""):
                return

            # Check if the trader is one of our elite traders
            handle = alert.get("trader") or alert.get("handle") or alert.get("username", "")
            if handle and handle in self._elite_traders:
                token_addr = alert.get("token_address") or alert.get("mint") or alert.get("contract", "")
                if not token_addr:
                    return

                if token_addr in self._traded_tokens:
                    return

                token_symbol = alert.get("token_symbol") or alert.get("symbol", "")
                trader = self._elite_traders[handle]

                logger.info("REAL-TIME: @%s buying %s!", handle, token_symbol or token_addr[:12])

                buy = {
                    "token_address": token_addr,
                    "token_symbol": token_symbol,
                    "chain": alert.get("chain", "solana"),
                    "trader_handle": handle,
                    "trader_pnl": trader["pnl"],
                    "trader_trades": trader["trades"],
                    "trader_followers": trader["followers"],
                    "trade_id": alert.get("id", ""),
                    "amount_usd": float(alert.get("amount_usd", 0) or 0),
                }

                portfolio = await self.db.get_portfolio()
                open_trades = await self.db.get_open_trades()
                held = {t["token_address"] for t in open_trades}

                if (portfolio and
                    len(open_trades) < settings.MAX_OPEN_POSITIONS and
                    token_addr not in held):

                    result = await self._copy_trade(buy, portfolio)
                    if result and self._notify_fn:
                        try:
                            await self._notify_fn(result)
                        except Exception as e:
                            logger.error("Notification error: %s", e)

        except json.JSONDecodeError:
            pass
        except Exception as e:
            logger.error("WebSocket alert error: %s", e)

    # ──────────────────────────────────────────────
    #  4. TRADE EXECUTION
    # ──────────────────────────────────────────────

    async def _copy_trade(self, buy: dict, portfolio: dict) -> dict | None:
        """Execute a paper trade copying an elite trader's buy."""
        token_addr = buy["token_address"]
        chain = buy.get("chain", "solana")

        # 0. Skip base currency mints (SOL, USDC, WSOL) — can't buy SOL with SOL
        SKIP_MINTS = {
            "So11111111111111111111111111111111111111112",   # Wrapped SOL
            "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
            "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
        }
        if token_addr in SKIP_MINTS:
            logger.debug("SKIP %s: Base currency mint (SOL/USDC/USDT)", buy.get("token_symbol", token_addr[:12]))
            return None

        # 1. Chain Filter (In LIVE mode, lock to Solana only to protect live wallet)
        if settings.TRADING_MODE == "LIVE" and chain.lower() != "solana":
            logger.debug("SKIP %s: Chain '%s' ignored in LIVE mode (only Solana allowed)",
                         buy.get("token_symbol", token_addr[:12]), chain)
            return None

        allowed_chains = [c.strip().lower() for c in settings.ALLOWED_CHAINS.split(",") if c.strip()]
        if allowed_chains and chain.lower() not in allowed_chains:
            logger.info("SKIP %s: Chain '%s' not allowed in settings", buy.get("token_symbol", token_addr[:12]), chain)
            return None

        # 2. Trader Cooldown Check (Auto-Blacklist)
        handle = buy.get("trader_handle", "")
        on_cooldown, cd_until = await self.db.is_trader_on_cooldown(handle)
        if on_cooldown:
            logger.info("SKIP: Trader @%s is in COOLDOWN until %s (loss limit protection)", handle, cd_until)
            return None

        # 2.5 Token Cooldown Check (Anti-Double Loss Protection)
        token_on_cd, cd_reason = await self.db.is_token_on_cooldown(token_addr, cooldown_hours=24.0)
        if token_on_cd:
            logger.info("SKIP %s: Token on COOLDOWN (%s) - avoiding repeat losses",
                        buy.get("token_symbol", token_addr[:8]), cd_reason)
            return None

        try:
            # Get current price
            price_data = await self.market_data.get_token_price(token_addr, chain)
            if not price_data or price_data.get("price_usd", 0) <= 0:
                logger.info("SKIP: No price for %s", buy.get("token_symbol", token_addr[:12]))
                return None

            entry_price = price_data["price_usd"]
            symbol = price_data.get("symbol") or buy.get("token_symbol") or "UNKNOWN"
            liquidity = price_data.get("liquidity_usd", 0)

            # 3. Anti-Chasing Spike Filter (Top-Buy Protection)
            spike_5m = price_data.get("price_change_5m", 0)
            if spike_5m >= settings.MAX_5M_SPIKE_PCT:
                logger.info("SKIP %s: Overextended 5m candle (+%.1f%% >= %.1f%%) - avoiding buying the top",
                            symbol, spike_5m, settings.MAX_5M_SPIKE_PCT)
                return None

            # Safety check (RugCheck + Honeypot + Liquidity)
            safety = await self.token_checker.check_token_safety(token_addr, chain)
            if safety["is_honeypot"]:
                logger.info("SKIP %s: HONEYPOT / RUG DETECTED (%s)", symbol, safety.get("honeypot_reason", "Unsafe"))
                return None
            if not safety["is_safe"] and safety["risk_level"] == "HIGH":
                logger.info("SKIP %s: High risk detected (%s)", symbol, ", ".join(safety.get("reasons", [])))
                return None

            # Map trader quality to trust score
            followers = buy.get("trader_followers", 0)
            pnl = buy.get("trader_pnl", 0)

            if pnl > 10000 and followers > 100:
                trust_score = 85
            elif pnl > 5000 and followers > 50:
                trust_score = 78
            elif pnl > 1000:
                trust_score = 72
            elif pnl > 500:
                trust_score = 65
            else:
                trust_score = 62

            # 4. Adaptive Trader Reputation Multiplier
            reputation = await self.db.get_trader_reputation(handle)
            size_multiplier = reputation.get("size_multiplier", 1.0)
            if reputation.get("win_rate", 50) >= 70.0 and reputation.get("trades", 0) >= 2:
                trust_score = min(92, trust_score + 8)
            elif reputation.get("win_rate", 50) < 40.0 and reputation.get("trades", 0) >= 2:
                trust_score = max(50, trust_score - 12)

            # 5. Whale Convergence Booster (Multi-Whale Confirmation)
            now_ts = datetime.now(timezone.utc).timestamp()
            recent_buyers = self._token_recent_buyers.setdefault(token_addr, [])
            # Keep buyers within last 30 minutes (1800s)
            recent_buyers = [b for b in recent_buyers if now_ts - b.get("timestamp", 0) <= 1800]
            self._token_recent_buyers[token_addr] = recent_buyers

            other_buyers = list({b["handle"] for b in recent_buyers if b.get("handle") != handle})
            is_convergence = len(other_buyers) > 0
            if is_convergence:
                trust_score = min(96, trust_score + 10)
                size_multiplier = min(1.65, size_multiplier * 1.35)
                logger.info("🚨 WHALE CONVERGENCE: @%s joined @%s in buying %s! Size boosted by 1.35x!",
                            handle, ", @".join(other_buyers), symbol)

            recent_buyers.append({"handle": handle, "timestamp": now_ts})

            # Position sizing & risk management
            current_balance = portfolio["current_balance"]
            position_size = self.risk_manager.calculate_position_size(trust_score, current_balance)
            position_size = round(position_size * size_multiplier, 2)
            if position_size <= 0:
                return None

            sl_price = self.risk_manager.get_stop_loss_price(entry_price, trust_score)
            tp_price = self.risk_manager.get_take_profit_price(entry_price, trust_score)

            # Record trader in our DB
            trader = await self.db.get_or_create_trader(
                telegram_user_id=buy["trader_handle"],
                username=buy["trader_handle"],
                display_name=f"FOMO: @{buy['trader_handle']}",
                channel_id="fomo.family"
            )

            # Record signal
            signal_id = await self.db.add_signal(
                trader_id=trader["id"],
                message_id=0,
                channel_id="fomo.family",
                token_address=token_addr,
                token_symbol=symbol,
                chain=chain,
                action="BUY",
                entry_price=entry_price,
                is_honeypot=False,
                liquidity_usd=liquidity,
                raw_message=(
                    f"FOMO copy: @{buy['trader_handle']} "
                    f"(PnL:${pnl:.0f}, {followers} followers) "
                    f"bought {symbol}"
                )
            )

            # Open paper trade
            trade_id = await self.paper_trader.open_position(
                signal_id=signal_id,
                trader_id=trader["id"],
                token_address=token_addr,
                token_symbol=symbol,
                chain=chain,
                entry_price=entry_price,
                position_size_usd=position_size,
                stop_loss_price=sl_price,
                take_profit_price=tp_price
            )

            if not trade_id or trade_id <= 0:
                logger.warning("Trade not opened for %s (execution skipped or failed)", symbol)
                return None

            self._traded_tokens.add(token_addr)

            # Check if live trade to extract tx_hash
            open_trades = await self.db.get_open_trades()
            current_trade = next((t for t in open_trades if t["id"] == trade_id), None)
            tx_hash = current_trade.get("tx_hash") if current_trade else None

            sl_pct = ((sl_price - entry_price) / entry_price) * 100
            tp_pct = ((tp_price - entry_price) / entry_price) * 100

            logger.info(
                "COPY TRADE #%d: %s bought by @%s (PnL:$%.0f) | $%.10f | "
                "Size:$%.2f | SL:%.1f%% | TP:+%.1f%%%s",
                trade_id, symbol, buy["trader_handle"], pnl,
                entry_price, position_size, sl_pct, tp_pct,
                f" | TX: {tx_hash}" if tx_hash else ""
            )

            return {
                "action": "TRADE_OPENED",
                "trade_id": trade_id,
                "token_symbol": symbol,
                "token_address": token_addr,
                "chain": chain,
                "entry_price": entry_price,
                "position_size": position_size,
                "trust_score": trust_score,
                "trader_name": f"FOMO: @{buy['trader_handle']}",
                "is_convergence": is_convergence,
                "convergence_traders": other_buyers if is_convergence else [],
                "tx_hash": tx_hash,
                "details": (
                    f"Copied @{buy['trader_handle']} from fomo.family\n"
                    f"PnL: ${pnl:.0f} | Followers: {followers}\n"
                    f"BUY {symbol} at ${entry_price:.10f}\n"
                    f"Size: ${position_size:.2f} | SL: {sl_pct:.1f}% | TP: +{tp_pct:.1f}%"
                ),
            }

        except Exception as e:
            logger.error("Copy trade error for %s: %s", token_addr[:12], e, exc_info=True)
            return None

    # ──────────────────────────────────────────────
    #  Stats
    # ──────────────────────────────────────────────

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    def get_stats(self) -> dict:
        return {
            "scan_count": self._scan_count,
            "elite_traders": len(self._elite_traders),
            "tokens_traded": len(self._traded_tokens),
            "trades_seen": len(self._known_trades),
            "ws_connected": self._ws_connected,
        }
