"""
FOMO Copy Trading Bot — Trade Engine (paper AND live)

This module used to be called "PaperTrader" while executing real money, and that
abstraction leak was the root cause of most of the money bugs. It is now explicitly a
TradeEngine with two modes, and the live path never models anything it can measure.

What changed, and why each one cost real money before:

  * REALIZED ENTRY. The old code applied `random.uniform(0.5, 1.5)%` synthetic slippage
    to LIVE fills and stored that as the entry price. SL/TP were therefore anchored to a
    random number. The entry price now comes from the on-chain fill (usd_spent / tokens).

  * REALIZED EXIT. Stop-loss PnL was computed at `stop_loss_price` rather than the fill,
    which is why every historical stop shows exactly -10.00% and every TP exactly
    +35.00%. PnL now comes from USDC actually received.

  * PERSISTED TRAIL. The trailing ratchet lived only in a dict, so every restart reset
    it to entry and handed back locked-in gains. It is now written to the DB.

  * LADDER ORDERING. Trailing activated at +10% while TP1 was at +20%, and the SL check
    ran first — so any 5% retrace closed 100% of the position before TP1 could ever
    fire (0 of 26 historical trades ever scaled out). The trail now engages only after
    TP1 has banked, so the ladder works as designed.

  * EXACT SELL AMOUNTS. Scale-outs applied a ratio to the live wallet balance. One
    second after TP1 the RPC still returned the pre-TP1 balance, so TP2 sold 50% of the
    ORIGINAL position and the final exit then failed with slippage error 6024, stranding
    the remainder. Sells now use exact base-unit amounts tracked in the DB.

  * BOUNDED EXIT RETRIES. A failing exit retried every 5 seconds forever with no counter
    and no alert, pinning a position slot. Failures are now counted, escalated, and
    surfaced to Telegram.
"""

import logging
import random
from datetime import datetime, timedelta, timezone

from config import settings
from core.market_data import MarketData
from database.db import Database

logger = logging.getLogger(__name__)

# A position whose exit has failed this many times is escalated to the operator
# instead of being retried silently forever.
MAX_EXIT_ATTEMPTS_BEFORE_ALERT = 5
MAX_EXIT_ATTEMPTS_BEFORE_GIVEUP = 40


class TradeEngine:
    """Position lifecycle for both paper and live trading."""

    def __init__(self, db: Database, market_data: MarketData, solana_trader=None):
        self.db = db
        self.market_data = market_data
        self.solana_trader = solana_trader
        self.on_event_callback = None
        self._alerted_exits = set()

    # ──────────────────────────────────────────────
    #  Helpers
    # ──────────────────────────────────────────────

    def _live_enabled(self, chain: str) -> bool:
        return (
            settings.TRADING_MODE == "LIVE"
            and (chain or "").lower() == "solana"
            and self.solana_trader is not None
            and bool(settings.SOLANA_PRIVATE_KEY)
        )

    async def _notify(self, payload: dict):
        if not self.on_event_callback:
            return
        try:
            await self.on_event_callback(payload)
        except Exception as e:
            logger.error("Notification error: %s", e)

    @staticmethod
    def _parse_ts(value) -> datetime | None:
        if not value:
            return None
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            try:
                dt = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
            except Exception:
                return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    # ──────────────────────────────────────────────
    #  Open
    # ──────────────────────────────────────────────

    async def open_position(self, signal_id: int, trader_id: int, token_address: str,
                             token_symbol: str, chain: str, entry_price: float,
                             position_size_usd: float, stop_loss_price: float,
                             take_profit_price: float, trader_handle: str = None,
                             whale_entry_usd: float = 0.0) -> int:
        """
        Open a position. Returns the trade id, or 0 if nothing was opened.

        Capital is reserved BEFORE the swap and refunded if the swap fails, so the book
        can never drift from reality because of a failed entry. For live trades the row
        is written with the REALIZED fill, and SL/TP are derived from that fill rather
        than from the pre-trade quote.
        """
        live = self._live_enabled(chain)

        # Risk distances are expressed relative to the quoted price; we re-apply the
        # same distances to whatever price we actually fill at.
        sl_distance_pct = (entry_price - stop_loss_price) / entry_price if entry_price > 0 else 0.0
        tp_distance_pct = (take_profit_price - entry_price) / entry_price if entry_price > 0 else 0.0

        # 1. Reserve capital atomically (guards against over-spend and lost updates)
        reserve = await self.db.debit_for_open(
            position_size_usd, None, f"reserve {token_symbol} ({'LIVE' if live else 'PAPER'})"
        )
        if not reserve.get("ok"):
            logger.warning("OPEN REJECTED %s: %s", token_symbol, reserve.get("error"))
            return 0

        fill_price = entry_price
        tokens_held = 0.0
        tokens_held_raw = 0
        usd_spent = position_size_usd
        tx_hash = None
        fees_sol = 0.0

        if live:
            try:
                sol_price = await self.market_data.get_sol_price_usd()
                logger.info("Executing LIVE BUY: $%.2f of %s", position_size_usd, token_symbol)
                buy = await self.solana_trader.buy_token(
                    private_key_b58=settings.SOLANA_PRIVATE_KEY,
                    token_mint=token_address,
                    amount_usd=position_size_usd,
                    slippage_bps=settings.ENTRY_SLIPPAGE_BPS,
                    sol_price=sol_price,
                )
            except Exception as e:
                logger.error("Live buy exception for %s: %s", token_symbol, e, exc_info=True)
                buy = {"success": False, "error": str(e)}

            if not buy.get("success"):
                # Refund the reservation — the money never left the wallet.
                await self.db.credit_balance(
                    position_size_usd, "OPEN_FAILED_REFUND", None,
                    f"{token_symbol}: {str(buy.get('error'))[:200]}",
                )
                logger.error("LIVE BUY FAILED for %s: %s", token_symbol, buy.get("error"))
                await self._notify({
                    "action": "LIVE_ERROR",
                    "token_symbol": token_symbol,
                    "details": (
                        f"Live buy failed — no funds moved, ${position_size_usd:.2f} returned "
                        f"to the book.\n\n{buy.get('error')}"
                    ),
                })
                if buy.get("gas_blocked"):
                    await self._notify({
                        "action": "GAS_WARNING",
                        "token_symbol": token_symbol,
                        "details": str(buy.get("error")),
                    })
                return 0

            # Realized truth from the chain
            fill_price = float(buy.get("entry_price_usd") or 0.0)
            tokens_held = float(buy.get("tokens_received") or 0.0)
            tokens_held_raw = int(buy.get("tokens_received_raw") or 0)
            usd_spent = float(buy.get("usd_spent") or position_size_usd)
            tx_hash = buy.get("signature")
            fees_sol = float(buy.get("fee_sol") or 0.0)

            if fill_price <= 0 or tokens_held <= 0:
                await self.db.credit_balance(
                    position_size_usd, "OPEN_FAILED_REFUND", None,
                    f"{token_symbol}: confirmed swap but unreadable fill",
                )
                logger.error("LIVE BUY for %s confirmed but fill unreadable — refunded", token_symbol)
                return 0

            # Reconcile the reservation against what was really spent.
            drift = position_size_usd - usd_spent
            if abs(drift) > 0.005:
                await self.db.credit_balance(
                    drift, "OPEN_FILL_ADJUST", None,
                    f"{token_symbol}: reserved ${position_size_usd:.4f}, spent ${usd_spent:.4f}",
                )

            slip_pct = ((fill_price - entry_price) / entry_price * 100) if entry_price > 0 else 0.0
            logger.info(
                "LIVE FILL %s: quoted $%.10f -> realized $%.10f (%+.2f%% slippage) | "
                "%.6f tokens for $%.4f",
                token_symbol, entry_price, fill_price, slip_pct, tokens_held, usd_spent,
            )
        else:
            # Paper mode only: model slippage so simulated results aren't optimistic.
            # This is explicitly NOT applied to live trades any more.
            slippage_pct = random.uniform(settings.PAPER_SLIPPAGE_MIN_PCT,
                                          settings.PAPER_SLIPPAGE_MAX_PCT) / 100
            fill_price = entry_price * (1 + slippage_pct)
            tokens_held = position_size_usd / fill_price if fill_price > 0 else 0.0
            usd_spent = position_size_usd
            logger.info(
                "PAPER OPEN %s: $%.10f (modelled slippage %.2f%%) size $%.2f",
                token_symbol, fill_price, slippage_pct * 100, position_size_usd,
            )

        # SL / TP anchored to the price we actually got
        adjusted_sl = fill_price * (1 - sl_distance_pct)
        adjusted_tp = fill_price * (1 + tp_distance_pct)

        wallet_id = None
        if live:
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
            entry_price=fill_price,
            position_size_usd=usd_spent,
            stop_loss_price=adjusted_sl,
            take_profit_price=adjusted_tp,
            is_live=live,
            tx_hash=tx_hash,
            tokens_held=tokens_held,
            wallet_id=wallet_id,
        )

        if not trade_id:
            logger.error("CRITICAL: %s filled on chain but the DB row could not be created. "
                         "Flagging for reconciliation.", token_symbol)
            await self._notify({
                "action": "LIVE_ERROR",
                "token_symbol": token_symbol,
                "details": "Bought on chain but failed to record the trade. Run /reconcile.",
            })
            return 0

        await self.db.record_fill(
            trade_id=trade_id, entry_price=fill_price, tokens_held=tokens_held,
            tokens_held_raw=tokens_held_raw, usd_spent=usd_spent, tx_hash=tx_hash,
            fees_sol=fees_sol,
        )
        if trader_handle:
            try:
                await self.db.set_trade_handle(trade_id, trader_handle, whale_entry_usd)
            except Exception:
                pass

        # Price just moved because of our own fill — don't serve a stale cache to the
        # SL checker 5 seconds from now.
        self.market_data.invalidate(token_address)
        return trade_id

    # ──────────────────────────────────────────────
    #  Monitor / close
    # ──────────────────────────────────────────────

    async def check_and_close_positions(self) -> list[dict]:
        """
        One monitoring pass over every open position.

        Order of operations per position:
          1. refresh price (fail safe if unreliable)
          2. stop loss / trailing stop
          3. TP1 -> TP2 -> TP3 ladder (may cascade within one pass on a gap up)
          4. time-based expiry
        """
        open_trades = await self.db.get_open_trades()
        closed_positions = []
        now = datetime.now(timezone.utc)

        for trade in open_trades:
            try:
                closed = await self._check_one(trade, now)
                if closed:
                    closed_positions.append(closed)
            except Exception as e:
                logger.error("Error checking position %s: %s",
                             trade.get("token_symbol", "?"), e, exc_info=True)
                continue

        return closed_positions

    async def _check_one(self, trade: dict, now: datetime) -> dict | None:
        trade_id = trade["id"]
        symbol = trade.get("token_symbol") or "?"

        if trade.get("needs_reconcile"):
            return None   # the reconciler owns this row until it is resolved

        entry_price = float(trade.get("entry_price") or 0.0)
        if entry_price <= 0:
            logger.error("Trade #%d (%s) has a non-positive entry price — flagging for reconcile",
                         trade_id, symbol)
            await self.db.mark_needs_reconcile(trade_id, True, "invalid entry price")
            return None

        price_data = await self.market_data.get_token_price(trade["token_address"], trade["chain"])
        if not price_data or price_data.get("price_usd", 0) <= 0:
            # Fail SAFE: we cannot act without a price, but we must not act on a guess.
            # The timeout exit below is the backstop for a permanently unpriceable token.
            logger.warning("No price for %s (trade #%d) — risk management paused this pass",
                           symbol, trade_id)
            return await self._maybe_timeout(trade, now, None)

        current_price = float(price_data["price_usd"])
        confidence = price_data.get("confidence", "medium")

        # A disagreement used to skip this position entirely, leaving it with NO stop
        # loss for as long as the sources differed — observed live at 4 minutes on a fast
        # mover. market_data now hands back the CONSERVATIVE (lower) price in that case,
        # so protective actions still run; only profit-taking waits for agreement, since
        # banking a tier on an uncertain high print is the error that actually costs money.
        protective_only = confidence == "low"
        if protective_only:
            logger.warning(
                "Price for %s is low-confidence (sources %.1f%% apart) — using the "
                "conservative price for stop-loss only, no profit-taking this pass",
                symbol, price_data.get("source_spread_pct", 0) or 0,
            )

        position_size = float(trade.get("position_size_usd") or 0.0)
        tokens_raw = int(trade.get("tokens_held_raw") or 0)
        stage = int(trade.get("is_scaled_out") or 0)
        price_change_pct = (current_price - entry_price) / entry_price * 100

        # ── Trailing ratchet (persisted) ────────────────────────
        highest = max(float(trade.get("highest_price") or 0.0), entry_price)
        if current_price > highest:
            highest = current_price
            await self.db.update_highest_price(trade_id, current_price)

        stop_loss = float(trade.get("stop_loss_price") or 0.0)

        # The trail only engages AFTER TP1 has banked. Previously it activated at +10%
        # while TP1 sat at +20%, so it always pre-empted the ladder and no trade in the
        # entire history ever scaled out.
        if stage >= 1:
            trail_distance = (settings.TRAIL_DISTANCE_AFTER_TP2_PCT if stage >= 2
                              else settings.TRAIL_DISTANCE_AFTER_TP1_PCT)
            activation = entry_price * (1 + settings.TRAIL_ACTIVATION_AFTER_TP1_PCT / 100)
            if highest >= activation:
                trailing_sl = highest * (1 - trail_distance / 100)
                if trailing_sl > stop_loss:
                    await self.db.update_stop_loss(trade_id, trailing_sl, highest)
                    stop_loss = trailing_sl
                    logger.info(
                        "TRAIL %s: SL -> $%.10f (high $%.10f, +%.1f%% from entry)",
                        symbol, trailing_sl, highest, (highest - entry_price) / entry_price * 100,
                    )

        # ── Stop loss / trailing stop ───────────────────────────
        if stop_loss > 0 and current_price <= stop_loss:
            status = "CLOSED_TRAIL" if stop_loss > entry_price else "CLOSED_SL"
            return await self._exit_position(trade, current_price, status,
                                             reason=f"price {current_price:.10f} <= SL {stop_loss:.10f}")

        # ── Tiered take-profit ladder ───────────────────────────
        # A tiny epsilon so a price sitting exactly on the target triggers. Without it
        # float error makes (1.20-1.00)/1.00*100 evaluate to 19.999999999999996 and the
        # tier silently waits for the next tick.
        EPS = 1e-9

        if protective_only:
            # Stop loss and trail have already been evaluated above; skip the ladder.
            return await self._maybe_timeout(trade, now, current_price)

        ladder = settings.TP_LADDER
        for idx, (trigger_pct, bank_of_original, lock_pct) in enumerate(ladder, start=1):
            if stage >= idx:
                continue                      # already banked
            if price_change_pct < trigger_pct - EPS:
                break                         # triggers ascend; nothing above can be hit

            # The last tier closes whatever is left, so a winner cannot sit on a slot
            # forever waiting for a target above it.
            if idx >= len(ladder):
                return await self._exit_position(
                    trade, current_price, f"CLOSED_TP{idx}",
                    reason=f"TP{idx} target +{trigger_pct:.0f}% reached")

            # Bank fractions are quoted against the ORIGINAL position, but the sell is a
            # fraction of what REMAINS, and the holding has already shrunk at every
            # earlier tier. Converting here is what keeps "take 20% off" meaning the same
            # thing at tier 1 and at tier 5.
            remaining_of_original = 1.0 - sum(t[1] for t in ladder[:idx - 1])
            if remaining_of_original <= 0:
                break
            sell_fraction = min(1.0, bank_of_original / remaining_of_original)

            # max() so a tier can only ever RAISE the stop. If the trailing stop has
            # already ratcheted above this tier's level, overwriting it would hand back
            # profit that was already locked in.
            lock_price = entry_price * (1 + lock_pct / 100.0)
            ok = await self._scale_out(trade, current_price, stage_target=idx,
                                        sell_fraction=sell_fraction,
                                        new_sl=max(lock_price, stop_loss))
            if not ok:
                return None
            trade = await self._refresh(trade_id) or trade
            stage = int(trade.get("is_scaled_out") or 0)
            position_size = float(trade.get("position_size_usd") or 0.0)
            stop_loss = float(trade.get("stop_loss_price") or 0.0)

        stale = await self._maybe_stale(trade, now, current_price, stage)
        if stale is not None:
            return stale

        return await self._maybe_timeout(trade, now, current_price)

    async def _maybe_stale(self, trade: dict, now: datetime, current_price: float,
                           stage: int) -> dict | None:
        """
        Close a position that banked a tier and then stopped going anywhere.

        A winner holding one of MAX_OPEN_POSITIONS slots is not free: every signal that
        arrives while the slots are full is a trade not taken. Once TP_STALE_AFTER_TIER
        has banked, the downside is already protected by that tier's locked stop, so
        there is little left to defend by waiting — but there is a real cost to doing so.
        """
        if settings.TP_STALE_HOURS <= 0 or stage < settings.TP_STALE_AFTER_TIER:
            return None
        since = (self._parse_ts(trade.get("last_scale_at"))
                 or self._parse_ts(trade.get("opened_at")))
        if not since:
            return None
        idle = now - since
        if idle < timedelta(hours=settings.TP_STALE_HOURS):
            return None
        hours = idle.total_seconds() / 3600.0
        logger.info(
            "STALE %s: TP%d banked and no further tier in %.1fh — closing to free the slot",
            trade.get("token_symbol"), stage, hours,
        )
        return await self._exit_position(
            trade, current_price, "CLOSED_STALE",
            reason=(f"TP{stage} banked, then idle {hours:.1f}h "
                    f"(>{settings.TP_STALE_HOURS:.0f}h) — freeing the position slot"))

    async def _refresh(self, trade_id: int) -> dict | None:
        for t in await self.db.get_open_trades():
            if t["id"] == trade_id:
                return t
        return None

    async def _maybe_timeout(self, trade: dict, now: datetime, current_price: float | None) -> dict | None:
        opened_at = self._parse_ts(trade.get("opened_at"))
        if not opened_at:
            return None
        if now - opened_at < timedelta(hours=settings.POSITION_TIMEOUT_HOURS):
            return None
        if current_price is None:
            # Unpriceable AND expired: liquidate at whatever the market gives us.
            logger.warning("Trade #%d (%s) expired and unpriceable — liquidating at market",
                           trade["id"], trade.get("token_symbol"))
            return await self._exit_position(trade, 0.0, "CLOSED_TIMEOUT",
                                             reason="expired, no price available")
        return await self._exit_position(trade, current_price, "CLOSED_TIMEOUT",
                                         reason=f"held > {settings.POSITION_TIMEOUT_HOURS}h")

    # ──────────────────────────────────────────────
    #  Scale-out
    # ──────────────────────────────────────────────

    async def _scale_out(self, trade: dict, current_price: float, stage_target: int,
                          sell_fraction: float, new_sl: float) -> bool:
        """
        Bank part of a winner. Returns True if the tier was booked.

        Live sells use an EXACT base-unit amount derived from the position's recorded
        holdings, never a ratio applied to the live wallet balance — that ratio-on-stale-
        balance bug is what made TP2 sell 50% of the original position one second after
        TP1 and then stranded the remainder behind a failed final exit.
        """
        trade_id = trade["id"]
        symbol = trade.get("token_symbol") or "?"
        position_size = float(trade.get("position_size_usd") or 0.0)
        tokens_raw = int(trade.get("tokens_held_raw") or 0)
        entry_price = float(trade.get("entry_price") or 0.0)
        price_change_pct = (current_price - entry_price) / entry_price * 100 if entry_price else 0.0

        sell_raw = int(tokens_raw * sell_fraction) if tokens_raw else 0
        usd_received = None
        exit_tx = None
        fees_sol = 0.0

        if trade.get("is_live") and self._live_enabled(trade.get("chain", "")):
            if sell_raw <= 0:
                logger.error("TP%d on %s: no recorded token amount to sell — flagging reconcile",
                             stage_target, symbol)
                await self.db.mark_needs_reconcile(trade_id, True, "missing tokens_held_raw")
                return False

            sell = await self.solana_trader.sell_token(
                private_key_b58=settings.SOLANA_PRIVATE_KEY,
                token_mint=trade["token_address"],
                sell_raw_amount=sell_raw,
                slippage_bps=settings.EXIT_SLIPPAGE_BPS,
            )
            if not sell.get("success"):
                attempts = await self.db.record_exit_failure(
                    trade_id, f"TP{stage_target}: {sell.get('error')}"
                )
                logger.error("LIVE TP%d sell failed for %s (attempt %d): %s",
                             stage_target, symbol, attempts, sell.get("error"))
                await self._escalate_exit_failure(trade, attempts, sell.get("error"))
                return False

            await self.db.reset_exit_failures(trade_id)
            usd_received = float(sell.get("usd_received") or 0.0)
            exit_tx = sell.get("signature")
            fees_sol = float(sell.get("fee_sol") or 0.0)
            sold_raw = int(sell.get("tokens_sold_raw") or sell_raw)
            remaining_raw = max(0, tokens_raw - sold_raw)
            # Profit measured against the cost basis of the slice we just sold.
            cost_basis = position_size * (sold_raw / tokens_raw) if tokens_raw else 0.0
            partial_pnl = usd_received - cost_basis
            new_size = max(0.0, position_size - cost_basis)
            logger.info("LIVE TP%d %s: sold %d units for $%.4f (cost $%.4f, profit $%+.4f)",
                        stage_target, symbol, sold_raw, usd_received, cost_basis, partial_pnl)
        else:
            remaining_raw = max(0, tokens_raw - sell_raw) if tokens_raw else 0
            cost_basis = position_size * sell_fraction
            partial_pnl = cost_basis * (price_change_pct / 100)
            new_size = position_size - cost_basis

        booked = await self.db.record_partial_scale_out(
            trade_id=trade_id,
            partial_pnl_usd=partial_pnl,
            new_size_usd=new_size,
            new_sl=new_sl,
            scale_stage=stage_target,
            usd_received=usd_received,
            tokens_remaining_raw=remaining_raw,
            fees_sol=fees_sol,
            exit_tx=exit_tx,
        )
        if not booked:
            return False

        pct_of_total = sell_fraction * 100
        logger.info(
            "TIERED TP%d HIT: %s at %+.1f%% | banked $%+.4f on %.0f%% of the position | SL -> $%.10f",
            stage_target, symbol, price_change_pct, partial_pnl, pct_of_total, new_sl,
        )
        await self._notify({
            "action": f"TRADE_SCALE_OUT_TP{stage_target}",
            "trade_id": trade_id,
            "token_symbol": symbol,
            "pnl_pct": price_change_pct,
            "pnl_usd": partial_pnl,
            "entry_price": entry_price,
            "current_price": current_price,
            "new_stop_loss": new_sl,
            "is_live": bool(trade.get("is_live")),
            "tx_hash": exit_tx,
        })
        return True

    # ──────────────────────────────────────────────
    #  Exit
    # ──────────────────────────────────────────────

    async def _exit_position(self, trade: dict, exit_price: float, status: str,
                              reason: str = "") -> dict | None:
        """
        Fully close a position. For live trades the sell must CONFIRM before the row is
        settled, and PnL is derived from the USDC actually received.
        """
        trade_id = trade["id"]
        symbol = trade.get("token_symbol") or "?"
        entry_price = float(trade.get("entry_price") or 0.0)
        position_size = float(trade.get("position_size_usd") or 0.0)
        tokens_raw = int(trade.get("tokens_held_raw") or 0)

        usd_received = None
        exit_tx = None
        fees_sol = 0.0

        if trade.get("is_live") and self._live_enabled(trade.get("chain", "")):
            sell = await self.solana_trader.sell_token(
                private_key_b58=settings.SOLANA_PRIVATE_KEY,
                token_mint=trade["token_address"],
                sell_raw_amount=tokens_raw if tokens_raw > 0 else None,
                sell_ratio=1.0,
                slippage_bps=settings.EXIT_SLIPPAGE_BPS,
            )

            if not sell.get("success"):
                if sell.get("zero_balance"):
                    # Tokens are genuinely gone (sold manually, or the buy never landed).
                    # Settle honestly at zero proceeds rather than booking a modelled PnL.
                    logger.warning(
                        "Exit %s: wallet holds none of this token. Settling as externally closed "
                        "with $0 proceeds — reconciliation will correct the book if needed.", symbol,
                    )
                    status = "CLOSED_EXTERNAL"
                    usd_received = 0.0
                else:
                    attempts = await self.db.record_exit_failure(trade_id, str(sell.get("error")))
                    logger.error("LIVE EXIT failed for %s (attempt %d): %s",
                                 symbol, attempts, sell.get("error"))
                    await self._escalate_exit_failure(trade, attempts, sell.get("error"))
                    return None
            else:
                await self.db.reset_exit_failures(trade_id)
                usd_received = float(sell.get("usd_received") or 0.0)
                exit_tx = sell.get("signature")
                fees_sol = float(sell.get("fee_sol") or 0.0)
                if sell.get("exit_price_usd"):
                    exit_price = float(sell["exit_price_usd"])

        if usd_received is not None:
            pnl_usd = usd_received - position_size
            pnl_pct = (pnl_usd / position_size * 100) if position_size > 0 else 0.0
        else:
            pnl_pct = ((exit_price - entry_price) / entry_price * 100) if entry_price > 0 else 0.0
            pnl_usd = position_size * (pnl_pct / 100)

        settled = await self.db.close_paper_trade(
            trade_id=trade_id, exit_price=exit_price, pnl_usd=pnl_usd, pnl_pct=pnl_pct,
            status=status, exit_tx_hash=exit_tx, usd_received=usd_received, fees_sol=fees_sol,
        )
        if not settled:
            return None    # already settled by another path — do not double count

        self._alerted_exits.discard(trade_id)
        self.market_data.invalidate(trade["token_address"])

        total_pnl = pnl_usd + float(trade.get("partial_pnl_usd") or 0.0)
        tag = "WIN" if total_pnl >= 0 else "LOSS"
        logger.info(
            "%s: %s | exit $%.10f | trade PnL $%+.4f (%.2f%%) | incl. scale-outs $%+.4f | %s | %s",
            tag, symbol, exit_price, pnl_usd, pnl_pct, total_pnl, status, reason,
        )

        try:
            await self.db.record_trader_trade_result(
                trade["trader_id"], total_pnl > 0,
                cooldown_losses=settings.TRADER_COOLDOWN_LOSSES,
                cooldown_hours=settings.TRADER_COOLDOWN_HOURS,
            )
        except Exception as e:
            logger.error("Error recording trader result: %s", e)

        return {
            "trade_id": trade_id,
            "token_symbol": symbol,
            "token_address": trade["token_address"],
            "entry_price": entry_price,
            "exit_price": exit_price,
            "pnl_usd": pnl_usd,
            "pnl_pct": pnl_pct,
            "total_pnl_usd": total_pnl,
            "partial_pnl_usd": float(trade.get("partial_pnl_usd") or 0.0),
            "status": status,
            "position_size": position_size,
            "usd_received": usd_received,
            "is_live": bool(trade.get("is_live")),
            "exit_tx_hash": exit_tx,
            "trader_name": trade.get("display_name", "Unknown"),
        }

    async def _escalate_exit_failure(self, trade: dict, attempts: int, error: str):
        """Make a stuck exit loud instead of letting it retry silently forever."""
        trade_id = trade["id"]
        symbol = trade.get("token_symbol") or "?"

        if attempts >= MAX_EXIT_ATTEMPTS_BEFORE_GIVEUP:
            await self.db.mark_needs_reconcile(
                trade_id, True, f"exit failed {attempts}x: {str(error)[:200]}"
            )
            await self._notify({
                "action": "EXIT_STUCK",
                "trade_id": trade_id,
                "token_symbol": symbol,
                "details": (
                    f"Could not exit {symbol} after {attempts} attempts. The position has been "
                    f"parked (it no longer blocks new trades) and needs manual attention.\n\n"
                    f"Last error: {error}"
                ),
            })
            logger.error("Trade #%d (%s) parked after %d failed exits", trade_id, symbol, attempts)
            return

        if attempts == MAX_EXIT_ATTEMPTS_BEFORE_ALERT and trade_id not in self._alerted_exits:
            self._alerted_exits.add(trade_id)
            await self._notify({
                "action": "EXIT_RETRY",
                "trade_id": trade_id,
                "token_symbol": symbol,
                "details": (
                    f"{symbol} has failed to exit {attempts} times and is still being retried.\n\n"
                    f"Last error: {error}"
                ),
            })

    # ──────────────────────────────────────────────
    #  Manual close
    # ──────────────────────────────────────────────

    async def manual_close(self, trade_id: int) -> dict | None:
        trade = next((t for t in await self.db.get_open_trades() if t["id"] == trade_id), None)
        if not trade:
            return None

        price = float(trade.get("entry_price") or 0.0)
        pinfo = await self.market_data.get_token_price(trade["token_address"], trade["chain"])
        if pinfo and pinfo.get("price_usd", 0) > 0:
            price = float(pinfo["price_usd"])

        return await self._exit_position(trade, price, "CLOSED_MANUAL", reason="manual /close")

    async def exit_position_now(self, trade_id: int, status: str = "CLOSED_MANUAL",
                                reason: str = "") -> dict | None:
        """
        Close a specific position at market immediately.

        Used by whale-sell mirroring: when the trader we copied exits, we exit too. That
        is what actually makes this a copy-trading bot — the previous version copied only
        entries and then applied its own invented exit ladder, which is a different
        strategy with different expectancy.
        """
        trade = next((t for t in await self.db.get_open_trades() if t["id"] == trade_id), None)
        if not trade:
            return None

        price = float(trade.get("entry_price") or 0.0)
        pinfo = await self.market_data.get_token_price(trade["token_address"], trade["chain"])
        if pinfo and pinfo.get("price_usd", 0) > 0:
            price = float(pinfo["price_usd"])

        return await self._exit_position(trade, price, status, reason=reason)

    # ──────────────────────────────────────────────
    #  Reconciliation — make the book match the chain
    # ──────────────────────────────────────────────

    async def reconcile(self, fix_balance: bool = True) -> dict:
        """
        Compare every open LIVE position against actual wallet holdings, and the book
        balance against actual USDC.

        This is what the bot never had. Without it, a swap that failed on chain left a
        phantom position whose fabricated PnL was credited to the real book — the
        mechanism that inflated the balance ~26x and produced a 100%-of-capital trade.
        """
        report = {"checked": 0, "phantom_closed": 0, "orphans": 0, "adopted": 0,
                  "dust": 0, "balance_adjusted": None,
                  "notes": [], "dust_notes": [], "errors": []}

        if not (settings.TRADING_MODE == "LIVE" and self.solana_trader
                and settings.SOLANA_WALLET_ADDRESS):
            report["notes"].append("Not in LIVE mode — nothing on chain to reconcile.")
            return report

        wallet = settings.SOLANA_WALLET_ADDRESS
        open_trades = await self.db.get_open_trades()

        for trade in open_trades:
            if not trade.get("is_live") or (trade.get("chain") or "").lower() != "solana":
                continue
            report["checked"] += 1
            trade_id = trade["id"]
            symbol = trade.get("token_symbol") or "?"

            try:
                bal = await self.solana_trader.get_token_balance(wallet, trade["token_address"])
            except Exception as e:
                report["errors"].append(f"{symbol}: balance read failed ({e})")
                continue

            if not bal.get("ok"):
                # The RPC could not answer. An outage must never be read as "the wallet
                # holds none of this token" — that would close a live position as phantom.
                report["errors"].append(
                    f"{symbol}: balance unknown (all RPCs failed) — skipped, not judged"
                )
                continue

            raw = int(bal.get("raw_amount") or 0)
            opened_at = self._parse_ts(trade.get("opened_at"))
            age = (datetime.now(timezone.utc) - opened_at).total_seconds() if opened_at else 1e9

            # Give the RPC indexer time to see a brand-new buy before judging it phantom.
            if raw <= 0 and age >= settings.RECONCILE_MIN_TRADE_AGE_SEC:
                settled = await self.db.close_paper_trade(
                    trade_id=trade_id, exit_price=0.0,
                    pnl_usd=-float(trade.get("position_size_usd") or 0.0), pnl_pct=-100.0,
                    status="CLOSED_PHANTOM", usd_received=0.0,
                )
                if settled:
                    report["phantom_closed"] += 1
                    msg = (f"{symbol}: DB said open but wallet holds none — the buy never landed. "
                           f"Row closed with $0 proceeds.")
                    report["notes"].append(msg)
                    logger.warning("RECONCILE: %s", msg)
                continue

            if raw > 0:
                recorded = int(trade.get("tokens_held_raw") or 0)
                if recorded <= 0:
                    await self.db.record_fill(
                        trade_id=trade_id,
                        entry_price=float(trade.get("entry_price") or 0.0),
                        tokens_held=float(bal.get("ui_amount") or 0.0),
                        tokens_held_raw=raw,
                        usd_spent=float(trade.get("usd_spent") or trade.get("position_size_usd") or 0.0),
                    )
                    report["notes"].append(f"{symbol}: back-filled on-chain holdings ({raw} units)")
                elif abs(raw - recorded) > max(1, recorded * 0.02):
                    await self.db.record_fill(
                        trade_id=trade_id,
                        entry_price=float(trade.get("entry_price") or 0.0),
                        tokens_held=float(bal.get("ui_amount") or 0.0),
                        tokens_held_raw=raw,
                        usd_spent=float(trade.get("usd_spent") or trade.get("position_size_usd") or 0.0),
                    )
                    report["notes"].append(
                        f"{symbol}: holdings drifted (DB {recorded} -> chain {raw}); corrected"
                    )
                if trade.get("needs_reconcile"):
                    await self.db.mark_needs_reconcile(trade_id, False)

        # Orphans: tokens in the wallet with no open position tracking them.
        try:
            tracked = {
                t["token_address"] for t in await self.db.get_open_trades()
                if t.get("is_live")
            }
            held = await self.solana_trader.list_nonempty_token_accounts(wallet)
            for h in held:
                mint = h.get("mint")
                if mint in (None, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                            "So11111111111111111111111111111111111111112"):
                    continue
                if mint not in tracked:
                    adopted = await self._adopt_orphan(h)
                    if adopted:
                        report["orphans"] += 1
                        report["adopted"] = report.get("adopted", 0) + 1
                        report["notes"].append(
                            f"ADOPTED orphan {adopted['symbol']} ({h.get('ui_amount')} tokens, "
                            f"~${adopted['value_usd']:.2f}) as trade #{adopted['trade_id']} — "
                            f"it now has a stop loss again"
                        )
                    else:
                        # Could not adopt: either unpriceable or worth less than the
                        # minimum position size. This is DUST, not a managed position,
                        # and it is a permanent state — reporting it as an "orphan"
                        # every cycle would alert the operator forever about nothing
                        # they can act on. Counted separately and left out of the
                        # actionable total.
                        report["dust"] = report.get("dust", 0) + 1
                        report.setdefault("dust_notes", []).append(
                            f"{h.get('ui_amount')} of {mint[:12]} (below the "
                            f"${settings.MIN_POSITION_SIZE_USD:.0f} minimum or unpriceable) "
                            f"— ignored, reclaim will sweep the account when it empties"
                        )
        except Exception as e:
            report["errors"].append(f"orphan scan failed: {e}")

        # Book balance vs real USDC. The wallet is the authority.
        if fix_balance:
            try:
                usdc = await self.solana_trader.get_usdc_balance(wallet)
                if usdc is None:
                    report["errors"].append(
                        "book balance NOT reconciled — on-chain USDC could not be read "
                        "(all RPCs failed). Leaving the book untouched."
                    )
                    logger.warning("Reconcile: USDC unreadable, refusing to adjust the book")
                    return report

                portfolio = await self.db.get_portfolio()
                book = float(portfolio["current_balance"]) if portfolio else 0.0

                # A read of exactly zero against a non-trivial book is far more likely to
                # be a bad read than a genuinely emptied wallet. Refuse to act on it.
                if usdc == 0.0 and book > 1.0:
                    report["errors"].append(
                        f"on-chain USDC read as $0.00 against a book of ${book:.2f} — "
                        f"treating that as a bad read, not an empty wallet. Book untouched."
                    )
                    logger.warning(
                        "Reconcile: refusing to zero a $%.2f book on a $0.00 USDC read", book
                    )
                    return report

                if abs(usdc - book) > max(0.50, book * 0.02):
                    await self.db.set_portfolio_balance(
                        usdc,
                        f"on-chain USDC ${usdc:.4f} vs book ${book:.4f} "
                        f"(drift ${usdc - book:+.4f})",
                    )
                    report["balance_adjusted"] = {"from": book, "to": usdc}
                    report["notes"].append(
                        f"book balance corrected from ${book:.2f} to on-chain ${usdc:.2f}"
                    )
            except Exception as e:
                report["errors"].append(f"balance reconcile failed: {e}")

        return report

    async def _adopt_orphan(self, holding: dict) -> dict | None:
        """
        Take an untracked wallet holding back under management.

        This is what makes a wiped database survivable. On a host without a persistent
        disk (a Render free Web Service, for example) every deploy, restart and sleep/wake
        destroys the DB: the open-position rows vanish while the tokens stay in the wallet.
        Previously those tokens became permanently unmanaged — no stop loss, no take
        profit, nothing watching them.

        We cannot recover the original entry price, so the position is adopted at the
        CURRENT price. PnL is therefore measured from adoption, not from the original buy,
        and the row is marked so that is never mistaken for real performance. The point is
        not accounting — it is getting a stop loss back onto live money.
        """
        mint = holding.get("mint")
        raw = int(holding.get("raw_amount") or 0)
        ui = float(holding.get("ui_amount") or 0.0)
        if not mint or raw <= 0 or ui <= 0:
            return None

        price_data = await self.market_data.get_token_price(mint, "solana")
        if not price_data or price_data.get("price_usd", 0) <= 0:
            return None

        price = float(price_data["price_usd"])
        value = ui * price
        # Dust is not worth a position slot; it will be swept by the rent reclaim instead.
        if value < settings.MIN_POSITION_SIZE_USD:
            return None

        symbol = price_data.get("symbol") or mint[:8]

        try:
            trader = await self.db.get_or_create_trader(
                telegram_user_id="__recovered__", username="__recovered__",
                display_name="Recovered position", channel_id="reconcile",
            )
            signal_id = await self.db.add_signal(
                trader_id=trader["id"], message_id=0, channel_id="reconcile",
                token_address=mint, token_symbol=symbol, chain="solana", action="BUY",
                entry_price=price, is_honeypot=False,
                liquidity_usd=price_data.get("liquidity_usd") or 0,
                raw_message=(
                    "Adopted by reconciliation: this token was in the wallet with no open "
                    "position tracking it (most likely a database reset). Entry price is the "
                    "price at adoption, NOT the original purchase price."
                ),
            )
            # Protect it with the widest stop tier — we have no idea where it really
            # entered, so we give it maximum room rather than stopping it out instantly.
            sl = price * (1 - settings.STOP_LOSS_DECENT_PCT / 100)
            tp = price * (1 + settings.TIERED_TP3_PCT / 100)

            trade_id = await self.db.add_paper_trade(
                signal_id=signal_id, trader_id=trader["id"], token_address=mint,
                token_symbol=symbol, chain="solana", entry_price=price,
                position_size_usd=value, stop_loss_price=sl, take_profit_price=tp,
                is_live=True, tx_hash=None, tokens_held=ui, wallet_id=None,
            )
            if not trade_id:
                return None

            await self.db.record_fill(
                trade_id=trade_id, entry_price=price, tokens_held=ui,
                tokens_held_raw=raw, usd_spent=value, tx_hash=None,
            )
            logger.warning(
                "RECONCILE ADOPTED %s: %.6f tokens worth $%.2f at $%.10f — stop set at "
                "$%.10f. PnL on this row is measured from adoption, not the original entry.",
                symbol, ui, value, price, sl,
            )
            await self._notify({
                "action": "POSITION_ADOPTED",
                "trade_id": trade_id,
                "token_symbol": symbol,
                "details": (
                    f"Found {ui:,.4f} {symbol} (~${value:.2f}) in the wallet with nothing "
                    f"tracking it — almost certainly a database reset.\n\n"
                    f"It is now managed again with a stop at -{settings.STOP_LOSS_DECENT_PCT:.0f}%. "
                    f"PnL for this position is counted from now, not from the original buy."
                ),
            })
            return {"trade_id": trade_id, "symbol": symbol, "value_usd": value}
        except Exception as e:
            logger.error("Could not adopt orphan %s: %s", mint[:12], e)
            return None

    # ──────────────────────────────────────────────
    #  Summaries
    # ──────────────────────────────────────────────

    async def get_portfolio_summary_async(self) -> dict:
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

        allocated = sum(float(t["position_size_usd"] or 0) for t in open_trades)
        win_rate = 0.0
        if portfolio["total_trades"]:
            win_rate = portfolio["winning_trades"] / portfolio["total_trades"] * 100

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
        return await self.db.get_open_trades()


# The class was named PaperTrader while it executed real money. Keep the old name as an
# alias so existing imports keep working, but the real name is TradeEngine.
PaperTrader = TradeEngine
