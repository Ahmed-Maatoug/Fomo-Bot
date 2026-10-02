"""
FOMO Copy Trading Bot — Copy Engine
Main orchestrator: parses signals, checks safety, scores traders, manages risk, and executes paper trades.
"""

import logging
from datetime import datetime, timezone

from database.db import Database
from core.market_data import MarketData
from core.token_checker import TokenChecker
from core.signal_parser import SignalParser
from core.trader_scorer import TraderScorer
from core.risk_manager import RiskManager
from core.paper_trader import PaperTrader

logger = logging.getLogger(__name__)


class CopyEngine:
    """
    The brain of the FOMO bot. Orchestrates the entire signal-to-trade pipeline:
    Parse → Safety Check → Score Trader → Risk Assessment → Paper Trade
    """

    def __init__(self, db: Database, market_data: MarketData, token_checker: TokenChecker,
                 signal_parser: SignalParser, trader_scorer: TraderScorer,
                 risk_manager: RiskManager, paper_trader: PaperTrader):
        self.db = db
        self.market_data = market_data
        self.token_checker = token_checker
        self.signal_parser = signal_parser
        self.trader_scorer = trader_scorer
        self.risk_manager = risk_manager
        self.paper_trader = paper_trader

    async def process_message(self, message_text: str, sender_id: str, sender_username: str,
                               sender_name: str, channel_id: str, message_id: int) -> dict:
        """
        Process an incoming message through the full copy-trading pipeline.
        
        Returns a result dict with:
            action: "NO_SIGNAL" | "PRICE_ERROR" | "TRACKED" | "REJECTED" | "TRADE_OPENED"
            details: Human-readable explanation
            + additional context fields
        """
        result = {
            "action": "NO_SIGNAL",
            "details": "",
            "signal_id": None,
            "trade_id": None,
            "token_symbol": None,
            "token_address": None,
            "trust_score": None,
            "entry_price": None,
            "position_size": None,
            "trader_name": sender_name or sender_username or "Unknown",
        }

        try:
            # ── Step 1: Parse signal from message ─────────────────
            signal = self.signal_parser.parse_message(message_text)
            if not signal:
                result["details"] = "No trading signal detected in message"
                logger.debug("No signal in message from %s: %s", sender_username, message_text[:80])
                return result

            token_address = signal["token_address"]
            token_symbol = signal.get("token_symbol")
            chain = signal.get("chain", "solana")
            action = signal.get("action", "BUY")

            result["token_address"] = token_address
            result["token_symbol"] = token_symbol

            logger.info("📡 Signal detected from %s: %s %s (%s) on %s",
                        sender_name, action, token_symbol or "???", token_address[:12], chain)

            # ── Step 2: Get or create trader record ───────────────
            trader = await self.db.get_or_create_trader(
                telegram_user_id=str(sender_id),
                username=sender_username or "",
                display_name=sender_name or sender_username or "Unknown",
                channel_id=str(channel_id)
            )
            result["trader_name"] = trader.get("display_name", "Unknown")

            # ── Step 3: Get token price ───────────────────────────
            price_data = await self.market_data.get_token_price(token_address, chain)
            if not price_data or price_data.get("price_usd", 0) <= 0:
                result["action"] = "PRICE_ERROR"
                result["details"] = f"Could not fetch price for {token_address[:12]}... on {chain}"
                logger.warning("Price fetch failed for %s on %s", token_address[:12], chain)
                return result

            entry_price = price_data["price_usd"]
            result["entry_price"] = entry_price

            # Use symbol from price data if not parsed
            if not token_symbol:
                token_symbol = price_data.get("symbol", "UNKNOWN")
                result["token_symbol"] = token_symbol

            # ── Step 4: Check token safety ────────────────────────
            safety = await self.token_checker.check_token_safety(token_address, chain)
            logger.info("🛡️ Safety check for %s: safe=%s, honeypot=%s, liquidity=$%.0f, risk=%s",
                        token_symbol, safety["is_safe"], safety["is_honeypot"],
                        safety["liquidity_usd"], safety["risk_level"])

            # ── Step 5: Record signal (always, for tracking) ──────
            signal_id = await self.db.add_signal(
                trader_id=trader["id"],
                message_id=message_id,
                channel_id=str(channel_id),
                token_address=token_address,
                token_symbol=token_symbol,
                chain=chain,
                action=action,
                entry_price=entry_price,
                is_honeypot=safety["is_honeypot"],
                liquidity_usd=safety["liquidity_usd"],
                raw_message=message_text
            )
            result["signal_id"] = signal_id

            # ── Step 6: Calculate trader trust score ──────────────
            trust_score = await self.trader_scorer.calculate_trust_score(trader["id"])
            result["trust_score"] = trust_score

            logger.info("📊 Trader %s trust score: %.1f (signals: %d)",
                        trader.get("display_name", "?"), trust_score, trader.get("total_signals", 0))

            # ── Step 7: Risk assessment ───────────────────────────
            should_trade, reason = await self.risk_manager.should_take_trade(
                signal=signal,
                safety_check=safety,
                trust_score=trust_score,
                trader_total_signals=trader.get("total_signals", 0)
            )

            if not should_trade:
                if trust_score == 0:
                    result["action"] = "TRACKED"
                    result["details"] = f"Signal tracked for performance monitoring. {reason}"
                    logger.info("📋 TRACKED: %s from %s — %s", token_symbol, sender_name, reason)
                else:
                    result["action"] = "REJECTED"
                    result["details"] = reason
                    logger.info("🚫 REJECTED: %s from %s — %s", token_symbol, sender_name, reason)
                return result

            # ── Step 8: Calculate position parameters ─────────────
            portfolio = await self.db.get_portfolio()
            current_balance = portfolio["current_balance"] if portfolio else 10000

            position_size = self.risk_manager.calculate_position_size(trust_score, current_balance)
            stop_loss = self.risk_manager.get_stop_loss_price(entry_price, trust_score)
            take_profit = self.risk_manager.get_take_profit_price(entry_price, trust_score)

            # Use signal's own TP/SL if provided
            if signal.get("stop_loss"):
                stop_loss = entry_price * (1 - signal["stop_loss"] / 100)
            if signal.get("take_profit"):
                take_profit = entry_price * (1 + signal["take_profit"] / 100)

            result["position_size"] = position_size

            # ── Step 9: Open paper trade ──────────────────────────
            trade_id = await self.paper_trader.open_position(
                signal_id=signal_id,
                trader_id=trader["id"],
                token_address=token_address,
                token_symbol=token_symbol,
                chain=chain,
                entry_price=entry_price,
                position_size_usd=position_size,
                stop_loss_price=stop_loss,
                take_profit_price=take_profit
            )

            # A failed/aborted execution returns 0 or None. The old code reported
            # TRADE_OPENED regardless, so the operator was told trades had opened that
            # had no DB row and no on-chain existence.
            if not trade_id:
                result["action"] = "REJECTED"
                result["details"] = (
                    "Execution did not complete — no position was opened and no funds moved."
                )
                logger.warning("Execution failed for %s; no position opened", token_symbol)
                return result

            result["action"] = "TRADE_OPENED"
            result["trade_id"] = trade_id
            result["details"] = (
                f"Paper trade opened: {action} {token_symbol} at ${entry_price:.10f} | "
                f"Size: ${position_size:.2f} | SL: ${stop_loss:.10f} | TP: ${take_profit:.10f} | "
                f"Trader: {sender_name} (score: {trust_score:.1f})"
            )

            logger.info(
                "🟢 TRADE OPENED #%d: %s %s at $%.10f | Size: $%.2f | SL: $%.10f | TP: $%.10f | Trader: %s (%.1f)",
                trade_id, action, token_symbol, entry_price, position_size,
                stop_loss, take_profit, sender_name, trust_score
            )

            return result

        except Exception as e:
            logger.error("Error processing message from %s: %s", sender_username, e, exc_info=True)
            result["action"] = "ERROR"
            result["details"] = f"Error processing signal: {str(e)}"
            return result
