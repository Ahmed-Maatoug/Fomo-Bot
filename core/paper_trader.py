"""
FOMO Copy Trading Bot — Paper Trader
Simulates trades with:
- Realistic slippage (0.5-1.5%)
- Trailing stop losses (lock in profits)
- Time-based position expiry (6h default)
- Proper portfolio tracking
"""

import logging
import random
from datetime import datetime, timezone, timedelta

from database.db import Database
from core.market_data import MarketData
from config import settings

logger = logging.getLogger(__name__)


class PaperTrader:
    """Paper and Live trading engine with professional-grade risk management."""

    def __init__(self, db: Database, market_data: MarketData, solana_trader=None):
        self.db = db
        self.market_data = market_data
        self.solana_trader = solana_trader
        # Track highest prices for trailing stops: {trade_id: highest_price}
        self._highest_prices = {}
        # Track scaled-out stages (TP1, TP2): {trade_id: stage_int}
        self._trade_tp_stages = {}
        self.on_event_callback = None

    async def open_position(self, signal_id: int, trader_id: int, token_address: str,
                             token_symbol: str, chain: str, entry_price: float,
                             position_size_usd: float, stop_loss_price: float,
                             take_profit_price: float) -> int:
        """
        Open a paper trade with realistic slippage.
        Returns the trade ID.
        """
        # Apply realistic slippage (0.5-1.5% worse entry for buys)
        slippage_pct = random.uniform(0.5, 1.5) / 100
        slipped_entry = entry_price * (1 + slippage_pct)

        # Adjust SL and TP for slipped entry (maintain the same % distances)
        sl_distance_pct = (entry_price - stop_loss_price) / entry_price
        tp_distance_pct = (take_profit_price - entry_price) / entry_price
        adjusted_sl = slipped_entry * (1 - sl_distance_pct)
        adjusted_tp = slipped_entry * (1 + tp_distance_pct)

        logger.info(
            "OPEN: %s | Entry: $%.10f (slipped %.2f%%) | Size: $%.2f | SL: $%.10f | TP: $%.10f",
            token_symbol, slipped_entry, slippage_pct * 100, position_size_usd,
            adjusted_sl, adjusted_tp
        )

        # Check if LIVE trading is active
        is_live = False
        tx_hash = None
        tokens_held = 0.0

        if (settings.TRADING_MODE == "LIVE" and 
            chain.lower() == "solana" and 
            self.solana_trader and 
            settings.SOLANA_PRIVATE_KEY):
            try:
                # Estimate SOL amount
                sol_price = 117.0
                try:
                    sol_data = await self.market_data.get_token_price("So11111111111111111111111111111111111111112", "solana")
                    if sol_data and sol_data.get("price_usd", 0) > 0:
                        sol_price = sol_data["price_usd"]
                except Exception:
                    pass

                logger.info("Executing LIVE ON-CHAIN BUY: Spending $%.2f on %s via Jupiter...",
                            position_size_usd, token_symbol)

                buy_res = await self.solana_trader.buy_token(
                    private_key_b58=settings.SOLANA_PRIVATE_KEY,
                    token_mint=token_address,
                    amount_usd=position_size_usd,
                    slippage_bps=300,
                    sol_price=sol_price
                )

                if buy_res.get("success"):
                    is_live = True
                    tx_hash = buy_res.get("signature")
                    tokens_held = float(buy_res.get("estimated_tokens", 0) or 0)
                    used_curr = buy_res.get("currency_used", "SOL")
                    logger.info("⚡ LIVE BUY SUCCESS via %s! Signature: %s", used_curr, tx_hash)
                else:
                    logger.error("Live buy failed on Jupiter: %s. Aborting trade.", buy_res.get("error"))
                    if self.on_event_callback:
                        try:
                            await self.on_event_callback({
                                "action": "LIVE_ERROR",
                                "token_symbol": token_symbol,
                                "details": f"Live swap failed: {buy_res.get('error')}. Funds preserved safely."
                            })
                        except Exception:
                            pass
                    return 0
            except Exception as e:
                logger.error("Live buy exception: %s", e, exc_info=True)
                return 0

        wallet_id = None
        if is_live:
            try:
                wallets = await self.db.get_managed_wallets()
                matched = [w for w in wallets if w.get("address") == settings.SOLANA_WALLET_ADDRESS]
                if matched:
                    wallet_id = matched[0]["id"]
            except Exception:
                pass

        trade_id = await self.db.add_paper_trade(
            signal_id=signal_id,
            trader_id=trader_id,
            token_address=token_address,
            token_symbol=token_symbol,
            chain=chain,
            entry_price=slipped_entry,
            position_size_usd=position_size_usd,
            stop_loss_price=adjusted_sl,
            take_profit_price=adjusted_tp,
            is_live=is_live,
            tx_hash=tx_hash,
            tokens_held=tokens_held,
            wallet_id=wallet_id
        )

        # Initialize highest price tracking for trailing stop
        self._highest_prices[trade_id] = slipped_entry

        # Deduct from portfolio
        portfolio = await self.db.get_portfolio()
        if portfolio:
            new_balance = portfolio["current_balance"] - position_size_usd
            await self.db.update_portfolio(
                current_balance=new_balance,
                total_trades=portfolio["total_trades"],
                winning_trades=portfolio["winning_trades"],
                total_pnl_usd=portfolio["total_pnl_usd"],
                total_pnl_pct=portfolio["total_pnl_pct"]
            )

        return trade_id

    async def check_and_close_positions(self) -> list[dict]:
        """
        Check all open positions against current prices.
        Implements:
        1. Stop Loss check
        2. Take Profit check
        3. Trailing Stop (move SL up as price rises)
        4. Time-based expiry (close after POSITION_TIMEOUT_HOURS)
        """
        open_trades = await self.db.get_open_trades()
        closed_positions = []
        now = datetime.now(timezone.utc)

        for trade in open_trades:
            try:
                trade_id = trade["id"]

                # ── Live On-Chain Sync Check ──────────
                # If in LIVE mode and the token was already sold manually in Phantom/Jupiter,
                # immediately detect that balance is 0, clear it from DB, and sync USDC balance.
                # Note: Only check if trade is >= 25 seconds old (allows RPC indexer to cache the new buy)
                opened_at_str = trade.get("opened_at")
                trade_age = 999.0
                if opened_at_str:
                    try:
                        if isinstance(opened_at_str, str):
                            try:
                                opened_at = datetime.fromisoformat(opened_at_str.replace('Z', '+00:00'))
                            except ValueError:
                                opened_at = datetime.strptime(opened_at_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                        else:
                            opened_at = opened_at_str
                        if opened_at.tzinfo is None:
                            opened_at = opened_at.replace(tzinfo=timezone.utc)
                        trade_age = (now - opened_at).total_seconds()
                    except Exception:
                        pass

                if (settings.TRADING_MODE == "LIVE" and
                    trade_age >= 25.0 and
                    trade.get("chain", "").lower() == "solana" and
                    self.solana_trader and
                    settings.SOLANA_WALLET_ADDRESS):
                    try:
                        tok_bal = await self.solana_trader.get_token_balance(
                            settings.SOLANA_WALLET_ADDRESS, trade["token_address"]
                        )
                        raw_bal = tok_bal.get("raw_amount", 0)
                        if raw_bal <= 0:
                            logger.info("SYNC: Token %s no longer in wallet (closed manually). Syncing position.", trade["token_symbol"])
                            cur_p = trade["entry_price"]
                            try:
                                pinfo = await self.market_data.get_token_price(trade["token_address"], trade["chain"])
                                if pinfo and pinfo.get("price_usd", 0) > 0:
                                    cur_p = pinfo["price_usd"]
                            except Exception:
                                pass
                            p_pnl_pct = ((cur_p - trade["entry_price"]) / trade["entry_price"] * 100) if trade["entry_price"] > 0 else 0.0
                            p_pnl_usd = trade["position_size_usd"] * (p_pnl_pct / 100)
                            await self.db.close_paper_trade(trade_id, cur_p, p_pnl_usd, p_pnl_pct, "CLOSED_MANUAL")
                            self._highest_prices.pop(trade_id, None)

                            # Resync portfolio balance with live on-chain USDC
                            usdc_live = await self.solana_trader.get_usdc_balance(settings.SOLANA_WALLET_ADDRESS)
                            if usdc_live > 0:
                                port = await self.db.get_portfolio()
                                if port:
                                    await self.db.update_portfolio(
                                        current_balance=usdc_live,
                                        total_trades=port["total_trades"] + 1,
                                        winning_trades=port["winning_trades"] + (1 if p_pnl_usd > 0 else 0),
                                        total_pnl_usd=port["total_pnl_usd"] + p_pnl_usd,
                                        total_pnl_pct=((usdc_live - port["initial_balance"]) / port["initial_balance"] * 100) if port["initial_balance"] > 0 else 0
                                    )
                            closed_positions.append({
                                "trade_id": trade_id,
                                "token_symbol": trade["token_symbol"],
                                "token_address": trade["token_address"],
                                "entry_price": trade["entry_price"],
                                "exit_price": cur_p,
                                "pnl_usd": p_pnl_usd,
                                "pnl_pct": p_pnl_pct,
                                "status": "CLOSED_MANUAL",
                                "position_size": trade["position_size_usd"],
                                "trader_name": trade.get("display_name", "Unknown"),
                            })
                            continue
                    except Exception as se:
                        logger.debug("Live sync check error for %s: %s", trade.get("token_symbol"), se)

                # Fetch current price
                price_data = await self.market_data.get_token_price(
                    trade["token_address"], trade["chain"]
                )

                if not price_data:
                    logger.warning("No price for %s", trade["token_symbol"])
                    continue

                current_price = price_data["price_usd"]
                entry_price = trade["entry_price"]
                position_size = trade["position_size_usd"]

                # Calculate current unrealized PnL
                price_change_pct = ((current_price - entry_price) / entry_price) * 100

                # ── Trailing Stop Logic ─────────────────
                highest = self._highest_prices.get(trade_id, entry_price)

                if current_price > highest:
                    self._highest_prices[trade_id] = current_price
                    highest = current_price

                # Activate trailing stop when price is up by activation threshold
                activation_pct = settings.TRAILING_STOP_ACTIVATION_PCT
                trail_distance_pct = settings.TRAILING_STOP_DISTANCE_PCT

                if highest > entry_price * (1 + activation_pct / 100):
                    # Trail is active — move SL up
                    trailing_sl = highest * (1 - trail_distance_pct / 100)

                    # Only move SL up, never down
                    if trailing_sl > trade["stop_loss_price"]:
                        trade["stop_loss_price"] = trailing_sl
                        logger.info(
                            "TRAIL: %s SL moved up to $%.10f (highest: $%.10f, +%.1f%%)",
                            trade["token_symbol"], trailing_sl, highest, 
                            ((highest - entry_price) / entry_price) * 100
                        )

                # ── Check Stop Loss ─────────────────────
                if current_price <= trade["stop_loss_price"]:
                    pnl_pct = ((trade["stop_loss_price"] - entry_price) / entry_price) * 100
                    pnl_usd = position_size * (pnl_pct / 100)

                    close_status = "CLOSED_SL"
                    # If SL was trailed above entry, it's actually a profitable trailing stop
                    if trade["stop_loss_price"] > entry_price:
                        close_status = "CLOSED_TRAIL"

                    closed_info = await self._close_trade(
                        trade, trade["stop_loss_price"], pnl_usd, pnl_pct, close_status
                    )
                    closed_positions.append(closed_info)
                    continue

                # ── 3-Tier Take-Profit (Scale-Out Architecture) ───────
                current_stage = self._trade_tp_stages.get(trade_id, trade.get("is_scaled_out", 0) or 0)

                # Tier 1: Sell 40% at +20% & Move Stop Loss to Breakeven ($0.00 Risk!)
                if current_stage < 1 and price_change_pct >= settings.TIERED_TP1_PCT:
                    partial_ratio = settings.TIERED_TP1_SELL_RATIO
                    sell_size = position_size * partial_ratio
                    partial_pnl_usd = sell_size * (price_change_pct / 100)
                    new_size = position_size - sell_size
                    new_sl = entry_price  # Move Stop Loss to Breakeven ($0 risk!)

                    # If live trade, execute partial sell (40%) on Jupiter
                    if trade.get("is_live") and self.solana_trader and settings.SOLANA_PRIVATE_KEY:
                        try:
                            sell_res = await self.solana_trader.sell_token_for_sol(
                                private_key_b58=settings.SOLANA_PRIVATE_KEY,
                                token_mint=trade["token_address"],
                                sell_ratio=partial_ratio,
                                slippage_bps=500
                            )
                            if sell_res.get("success"):
                                logger.info("⚡ LIVE TP1 CONFIRMED on Solscan: %s", sell_res.get("solscan_url"))
                        except Exception as e:
                            logger.error("Live TP1 sell error: %s", e)

                    await self.db.record_partial_scale_out(trade_id, partial_pnl_usd, new_size, new_sl, scale_stage=1)
                    self._trade_tp_stages[trade_id] = 1
                    trade["position_size_usd"] = new_size
                    trade["stop_loss_price"] = new_sl
                    trade["is_scaled_out"] = 1
                    position_size = new_size
                    current_stage = 1

                    logger.info(
                        "TIERED TP1 HIT: %s surged +%.1f%%! Sold 40%% for +$%.2f profit. Stop Loss moved to BREAKEVEN ($0 risk)!",
                        trade["token_symbol"], price_change_pct, partial_pnl_usd
                    )

                    if self.on_event_callback:
                        try:
                            await self.on_event_callback({
                                "action": "TRADE_SCALE_OUT_TP1",
                                "trade_id": trade_id,
                                "token_symbol": trade["token_symbol"],
                                "pnl_pct": price_change_pct,
                                "pnl_usd": partial_pnl_usd,
                                "entry_price": entry_price,
                                "current_price": current_price
                            })
                        except Exception as e:
                            logger.error("Scale out TP1 callback error: %s", e)

                # Tier 2: Sell 50% of remaining (30% of total) at +45% & Lock +15% Guaranteed Profit on Runner
                if current_stage < 2 and price_change_pct >= settings.TIERED_TP2_PCT:
                    partial_ratio = settings.TIERED_TP2_SELL_RATIO
                    sell_size = position_size * partial_ratio
                    partial_pnl_usd = sell_size * (price_change_pct / 100)
                    new_size = position_size - sell_size
                    new_sl = entry_price * 1.15  # Guaranteed +15% profit on the runner!

                    # If live trade, execute partial sell on Jupiter
                    if trade.get("is_live") and self.solana_trader and settings.SOLANA_PRIVATE_KEY:
                        try:
                            sell_res = await self.solana_trader.sell_token_for_sol(
                                private_key_b58=settings.SOLANA_PRIVATE_KEY,
                                token_mint=trade["token_address"],
                                sell_ratio=partial_ratio,
                                slippage_bps=500
                            )
                            if sell_res.get("success"):
                                logger.info("⚡ LIVE TP2 CONFIRMED on Solscan: %s", sell_res.get("solscan_url"))
                        except Exception as e:
                            logger.error("Live TP2 sell error: %s", e)

                    await self.db.record_partial_scale_out(trade_id, partial_pnl_usd, new_size, new_sl, scale_stage=2)
                    self._trade_tp_stages[trade_id] = 2
                    trade["position_size_usd"] = new_size
                    trade["stop_loss_price"] = new_sl
                    trade["is_scaled_out"] = 2
                    position_size = new_size
                    current_stage = 2

                    logger.info(
                        "TIERED TP2 HIT: %s surged +%.1f%%! Sold 30%% for +$%.2f profit. Stop Loss locked at +15%% GUARANTEED PROFIT!",
                        trade["token_symbol"], price_change_pct, partial_pnl_usd
                    )

                    if self.on_event_callback:
                        try:
                            await self.on_event_callback({
                                "action": "TRADE_SCALE_OUT_TP2",
                                "trade_id": trade_id,
                                "token_symbol": trade["token_symbol"],
                                "pnl_pct": price_change_pct,
                                "pnl_usd": partial_pnl_usd,
                                "entry_price": entry_price,
                                "current_price": current_price
                            })
                        except Exception as e:
                            logger.error("Scale out TP2 callback error: %s", e)

                # Tier 3: Moonbag Runner at +80%+ or Trailing Stop
                tp3_target = entry_price * (1 + settings.TIERED_TP3_PCT / 100)
                if current_price >= tp3_target:
                    pnl_pct = ((current_price - entry_price) / entry_price) * 100
                    pnl_usd = position_size * (pnl_pct / 100)

                    closed_info = await self._close_trade(
                        trade, current_price, pnl_usd, pnl_pct, "CLOSED_TP3"
                    )
                    closed_positions.append(closed_info)
                    continue

                # ── Time-based Expiry ───────────────────
                opened_at_str = trade.get("opened_at")
                if opened_at_str:
                    try:
                        if isinstance(opened_at_str, str):
                            try:
                                opened_at = datetime.fromisoformat(opened_at_str.replace('Z', '+00:00'))
                            except ValueError:
                                opened_at = datetime.strptime(opened_at_str, "%Y-%m-%d %H:%M:%S")
                                opened_at = opened_at.replace(tzinfo=timezone.utc)
                        else:
                            opened_at = opened_at_str

                        if opened_at.tzinfo is None:
                            opened_at = opened_at.replace(tzinfo=timezone.utc)

                        timeout = timedelta(hours=settings.POSITION_TIMEOUT_HOURS)
                        if now - opened_at >= timeout:
                            # Close at current market price
                            pnl_pct = price_change_pct
                            pnl_usd = position_size * (pnl_pct / 100)

                            closed_info = await self._close_trade(
                                trade, current_price, pnl_usd, pnl_pct, "CLOSED_TIMEOUT"
                            )
                            closed_positions.append(closed_info)
                            logger.info(
                                "TIMEOUT: %s closed after %.0fh | PnL: $%.2f (%.1f%%)",
                                trade["token_symbol"], settings.POSITION_TIMEOUT_HOURS,
                                pnl_usd, pnl_pct
                            )
                            continue
                    except Exception as e:
                        logger.warning("Error parsing opened_at for trade %d: %s", trade_id, e)

            except Exception as e:
                logger.error("Error checking position %s: %s",
                             trade.get("token_symbol", "?"), e)
                continue

        return closed_positions

    async def _close_trade(self, trade: dict, exit_price: float, pnl_usd: float,
                            pnl_pct: float, status: str) -> dict:
        """Close a trade and update portfolio."""
        trade_id = trade["id"]

        # If live trade, execute full sell on Jupiter DEX
        exit_tx = None
        if trade.get("is_live") and self.solana_trader and settings.SOLANA_PRIVATE_KEY:
            try:
                sell_res = await self.solana_trader.sell_token_for_sol(
                    private_key_b58=settings.SOLANA_PRIVATE_KEY,
                    token_mint=trade["token_address"],
                    sell_ratio=1.0,
                    slippage_bps=500
                )
                if sell_res.get("success"):
                    exit_tx = sell_res.get("signature")
                    logger.info("⚡ LIVE FULL EXIT CONFIRMED on Solscan: %s", sell_res.get("solscan_url"))
                else:
                    err_msg = sell_res.get("error", "Unknown error")
                    if "Zero token balance" in err_msg:
                        logger.info("Live sell: token already zero in wallet for %s. Closing record.", trade["token_symbol"])
                    else:
                        logger.error("Live exit swap failed on Jupiter for %s: %s. Retrying next pulse.", trade["token_symbol"], err_msg)
                        return None
            except Exception as e:
                logger.error("Live exit sell error: %s", e)
                return None

        await self.db.close_paper_trade(trade_id, exit_price, pnl_usd, pnl_pct, status, exit_tx_hash=exit_tx)

        # Clean up trailing stop tracking
        self._highest_prices.pop(trade_id, None)

        # Update portfolio: return position + PnL to balance
        portfolio = await self.db.get_portfolio()
        if portfolio:
            position_size = trade["position_size_usd"]
            new_balance = portfolio["current_balance"] + position_size + pnl_usd

            # Recalculate stats from all closed trades
            all_trades = await self.db.get_all_trades(limit=1000)
            closed_trades = [t for t in all_trades if t["status"] != "OPEN"]
            total_closed = len(closed_trades)
            winning_closed = sum(1 for t in closed_trades if t["pnl_usd"] > 0)
            total_pnl = sum(t["pnl_usd"] for t in closed_trades)
            initial = portfolio["initial_balance"]
            total_pnl_pct = (total_pnl / initial * 100) if initial > 0 else 0

            await self.db.update_portfolio(
                current_balance=new_balance,
                total_trades=total_closed,
                winning_trades=winning_closed,
                total_pnl_usd=total_pnl,
                total_pnl_pct=total_pnl_pct
            )

        result_tag = "WIN" if pnl_usd >= 0 else "LOSS"
        pnl_sign = "+" if pnl_usd >= 0 else ""
        logger.info(
            "%s: %s | Exit: $%.10f | PnL: %s$%.2f (%s%.1f%%) | %s",
            result_tag, trade["token_symbol"], exit_price,
            pnl_sign, pnl_usd, pnl_sign, pnl_pct, status
        )

        # Update trader reputation and consecutive losses tracker
        try:
            await self.db.record_trader_trade_result(
                trade["trader_id"],
                pnl_usd > 0,
                cooldown_losses=settings.TRADER_COOLDOWN_LOSSES,
                cooldown_hours=settings.TRADER_COOLDOWN_HOURS
            )
        except Exception as e:
            logger.error("Error recording trader result in DB: %s", e)

        return {
            "trade_id": trade_id,
            "token_symbol": trade["token_symbol"],
            "token_address": trade["token_address"],
            "entry_price": trade["entry_price"],
            "exit_price": exit_price,
            "pnl_usd": pnl_usd,
            "pnl_pct": pnl_pct,
            "status": status,
            "position_size": trade["position_size_usd"],
            "trader_name": trade.get("display_name", "Unknown"),
        }

    async def get_portfolio_summary_async(self) -> dict:
        """Get comprehensive portfolio summary."""
        portfolio = await self.db.get_portfolio()
        open_trades = await self.db.get_open_trades()

        if not portfolio:
            return {
                "initial_balance": settings.PAPER_TRADING_BALANCE,
                "current_balance": settings.PAPER_TRADING_BALANCE,
                "total_pnl_usd": 0, "total_pnl_pct": 0,
                "total_trades": 0, "winning_trades": 0,
                "win_rate": 0, "open_positions": 0,
                "open_positions_value": 0, "allocated_capital": 0,
            }

        allocated = sum(t["position_size_usd"] for t in open_trades)
        win_rate = 0
        if portfolio["total_trades"] > 0:
            win_rate = (portfolio["winning_trades"] / portfolio["total_trades"]) * 100

        return {
            "initial_balance": portfolio["initial_balance"],
            "current_balance": portfolio["current_balance"],
            "total_pnl_usd": portfolio["total_pnl_usd"],
            "total_pnl_pct": portfolio["total_pnl_pct"],
            "total_trades": portfolio["total_trades"],
            "winning_trades": portfolio["winning_trades"],
            "win_rate": win_rate,
            "open_positions": len(open_trades),
            "open_positions_value": allocated,
            "allocated_capital": allocated,
        }

    async def get_open_positions_async(self) -> list[dict]:
        """Get all open positions."""
        return await self.db.get_open_trades()

    async def manual_close(self, trade_id: int) -> dict | None:
        """Manually close an open position immediately at market price."""
        open_trades = await self.db.get_open_trades()
        trade = next((t for t in open_trades if t["id"] == trade_id), None)
        if not trade:
            return None

        # Fetch current price
        cur_price = trade["entry_price"]
        try:
            pinfo = await self.market_data.get_token_price(trade["token_address"], trade["chain"])
            if pinfo and pinfo.get("price_usd", 0) > 0:
                cur_price = pinfo["price_usd"]
        except Exception:
            pass

        entry = trade["entry_price"]
        pnl_pct = ((cur_price - entry) / entry * 100) if entry > 0 else 0.0
        pnl_usd = trade["position_size_usd"] * (pnl_pct / 100)

        closed = await self._close_trade(trade, cur_price, pnl_usd, pnl_pct, "CLOSED_MANUAL")
        return closed
