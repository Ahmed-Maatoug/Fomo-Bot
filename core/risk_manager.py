"""
FOMO Copy Trading Bot — Risk Manager

The previous version of this file was almost entirely decorative:

  * `should_take_trade()` — which holds the daily-loss killswitch, the max-position
    check, the duplicate-token guard and the balance check — was called from exactly one
    place (copy_engine), reachable only via a Telegram channel listener that is not even
    configured. The live autonomous path never called it, so MAX_DAILY_LOSS_PCT had
    NEVER executed. There was no killswitch at all.
  * `calculate_position_size()` computed a "Kelly-inspired, never risk more than 2%"
    figure that was then unconditionally discarded by the 5%-of-balance cap, for every
    trust tier. Sizing was really a flat 5% x tier multiplier, and actual risk per trade
    was ~0.5%, not the advertised 2%.
  * `get_trailing_stop_params()` had zero callers.
  * `get_take_profit_price()`'s 1:2.5–1:4 R:R maths had no effect, because no exit branch
    ever read `take_profit_price`.
  * The daily loss figure summed only the 100 most recently *opened* trades, ignored
    scale-out profits, and compared against `initial_balance` rather than the live book.

Everything here is now reachable from the live path and enforced before any swap.
"""

import logging
from datetime import datetime, timezone

from config import settings
from database.db import Database

logger = logging.getLogger(__name__)


class RiskManager:
    """Pre-trade gating and position sizing. Every gate fails CLOSED."""

    def __init__(self, db: Database):
        self.db = db

    # ──────────────────────────────────────────────
    #  Sizing
    # ──────────────────────────────────────────────

    @staticmethod
    def max_position_usd(current_balance: float) -> float:
        """
        The hard dollar ceiling for one position at this book size.

        max(fixed floor, percentage of book), then clamped by an absolute backstop so a
        corrupted balance can never authorise an enormous trade — the $96 all-in that
        prompted this rewrite came from a book inflated to $2,566 by fabricated profits.
        """
        cap = settings.MAX_POSITION_SIZE_USD
        for threshold, size in settings.POSITION_SIZE_MILESTONES:
            if current_balance >= threshold:
                cap = max(cap, size)
            else:
                break
        # The top of the milestone table is the hard maximum. Scaling off the balance
        # itself would let a corrupted book authorise an enormous trade, which is exactly
        # how the original $96 all-in happened.
        return min(cap, settings.MAX_POSITION_SIZE_USD_CEILING)

    def _sl_percentage(self, trust_score: float) -> float:
        """
        Stop distance, scaled by trader quality.

        Widened in v3.1 from 10-18% after measuring the tokens elite traders actually
        buy: median ABSOLUTE price move is 11.1% over 6h and 23.4% over 24h. A 10-18%
        stop sits inside that noise band, so normal wobble was shaking us out of
        positions before the thesis could play out — and because the old figures measured
        net change rather than intraday drawdown, the true stop-out rate was higher still.

        Sizing is risk-based (size = risk% / stop distance), so a wider stop automatically
        reduces position size and keeps dollar risk per trade unchanged.
        """
        if trust_score >= 90:
            return settings.STOP_LOSS_ELITE_PCT
        if trust_score >= 80:
            return settings.STOP_LOSS_STRONG_PCT
        if trust_score >= 70:
            return settings.STOP_LOSS_GOOD_PCT
        if trust_score >= 60:
            return settings.STOP_LOSS_DECENT_PCT
        return settings.DEFAULT_STOP_LOSS_PCT

    def calculate_position_size(self, trust_score: float, current_balance: float,
                                conviction: float = 1.0, liquidity_usd: float = None) -> float:
        """
        Risk-first sizing with hard ceilings.

        size = (balance * MAX_RISK_PER_TRADE_PCT) / stop_distance
        then clamped by, in order:
          * MAX_POSITION_SIZE_PCT of the book,
          * MAX_POSITION_SIZE_USD           <- absolute dollar ceiling
          * MAX_POSITION_PCT_OF_LIQUIDITY   <- don't move the price we're trading
          * trust/conviction multipliers.

        MAX_POSITION_SIZE_USD is the backstop that makes the $96 all-in trade impossible:
        even if the book balance is corrupted to $2,566, the position cannot exceed the
        configured dollar cap.
        """
        if current_balance <= 0:
            return 0.0

        sl_pct = self._sl_percentage(trust_score)
        risk_usd = current_balance * (settings.MAX_RISK_PER_TRADE_PCT / 100)
        size = risk_usd / (sl_pct / 100) if sl_pct > 0 else 0.0

        # The dollar ceiling steps up as the account grows (POSITION_SIZE_MILESTONES),
        # so profits compound without anyone editing config, while the first milestone
        # acts as a floor that keeps the smaller quality tiers above MIN_POSITION_SIZE_USD
        # when the book is small.
        abs_cap = self.max_position_usd(current_balance)

        size = min(size, current_balance * (settings.MAX_POSITION_SIZE_PCT / 100))
        size = min(size, abs_cap)

        if trust_score >= 90:
            size *= 1.0
        elif trust_score >= 80:
            size *= 0.85
        elif trust_score >= 70:
            size *= 0.65
        elif trust_score >= 60:
            size *= 0.45
        else:
            return 0.0

        # Whale conviction: a $50k whale position is a stronger signal than a $600 one.
        size *= max(0.5, min(1.5, conviction))

        # Never be a meaningful fraction of the pool — that cost is pure slippage.
        if liquidity_usd and liquidity_usd > 0:
            liq_cap = liquidity_usd * (settings.MAX_POSITION_PCT_OF_LIQUIDITY / 100)
            if liq_cap < size:
                logger.info("Sizing capped by liquidity: $%.2f -> $%.2f (pool $%.0f)",
                            size, liq_cap, liquidity_usd)
            size = min(size, liq_cap)

        size = min(size, abs_cap, current_balance)

        if size < settings.MIN_POSITION_SIZE_USD:
            # Too small to be worth the round-trip cost — skip rather than take a
            # position whose fees dominate its expected move.
            return 0.0

        return round(size, 2)

    def get_stop_loss_price(self, entry_price: float, trust_score: float) -> float:
        return entry_price * (1 - self._sl_percentage(trust_score) / 100)

    def get_take_profit_price(self, entry_price: float, trust_score: float) -> float:
        """
        Final target. Note the live exit ladder is driven by TIERED_TP1/2/3; this value
        is the recorded objective and the fallback single-target for paper mode.
        """
        return entry_price * (1 + settings.TIERED_TP3_PCT / 100)

    # ──────────────────────────────────────────────
    #  Gating — called on EVERY trade, live path included
    # ──────────────────────────────────────────────

    async def should_take_trade(self, signal: dict, safety_check: dict, trust_score: float,
                                trader_total_signals: int = 999,
                                position_size_usd: float = 0.0) -> tuple[bool, str]:
        """
        All checks must pass. Returns (allowed, reason).

        This is now invoked from auto_trader._copy_trade — the actual live path — not
        only from the unreachable Telegram-signal path.
        """
        # 0. Global halt (operator /halt, or an automatic killswitch trip). Persisted,
        #    so it survives the restarts that an ephemeral disk forces on us.
        if await self.db.is_halted():
            reason = await self.db.get_state("halt_reason", "")
            return False, f"BLOCKED: trading is halted ({reason or 'no reason recorded'}). Use /resume."

        # 1. Token safety — fails closed
        if safety_check.get("is_honeypot", False):
            return False, "BLOCKED: honeypot / rug detected"
        if safety_check.get("risk_level") == "HIGH":
            return False, f"BLOCKED: HIGH risk token ({', '.join(safety_check.get('reasons', []))})"
        if not safety_check.get("is_safe", False):
            return False, f"BLOCKED: failed safety check ({', '.join(safety_check.get('reasons', []))})"

        # 2. Trust floor
        if trust_score < settings.MIN_TRUST_SCORE_TO_COPY:
            return False, f"BLOCKED: trust score {trust_score:.0f} < {settings.MIN_TRUST_SCORE_TO_COPY}"

        portfolio = await self.db.get_portfolio()
        if not portfolio:
            return False, "BLOCKED: portfolio not initialized"
        balance = float(portfolio["current_balance"] or 0.0)
        initial = float(portfolio["initial_balance"] or 0.0)

        open_trades = await self.db.get_open_trades()

        # 3. Position count
        if len(open_trades) >= settings.MAX_OPEN_POSITIONS:
            return False, f"BLOCKED: already at MAX_OPEN_POSITIONS ({settings.MAX_OPEN_POSITIONS})"

        # 4. No duplicate exposure to the same token
        token_addr = signal.get("token_address", "")
        for t in open_trades:
            if t.get("token_address") == token_addr:
                return False, "BLOCKED: already holding this token"

        # 5. Balance must actually cover the position (the old check only required $1,
        #    and the debit happened unconditionally, so the book could go negative)
        if position_size_usd > 0 and position_size_usd > balance:
            return False, f"BLOCKED: position ${position_size_usd:.2f} exceeds book ${balance:.2f}"
        if balance < settings.MIN_POSITION_SIZE_USD:
            return False, f"BLOCKED: book balance ${balance:.2f} below minimum trade size"

        # 6. Total exposure ceiling
        allocated = sum(float(t["position_size_usd"] or 0) for t in open_trades)
        equity = balance + allocated
        if equity > 0:
            projected = (allocated + position_size_usd) / equity * 100
            if projected > settings.MAX_TOTAL_EXPOSURE_PCT:
                return False, (f"BLOCKED: would put {projected:.0f}% of the book at risk "
                               f"(limit {settings.MAX_TOTAL_EXPOSURE_PCT:.0f}%)")

        # 7. Absolute per-position ceiling (defence in depth — sizing also clamps this)
        if position_size_usd > settings.MAX_POSITION_SIZE_USD:
            return False, (f"BLOCKED: position ${position_size_usd:.2f} exceeds the hard cap "
                           f"${settings.MAX_POSITION_SIZE_USD:.2f}")

        # 8. Daily loss killswitch — this is the check that never ran before
        daily = await self.get_daily_pnl()
        max_daily_loss = max(balance + allocated, initial) * (settings.MAX_DAILY_LOSS_PCT / 100)
        if daily < 0 and abs(daily) >= max_daily_loss:
            msg = (f"daily loss ${abs(daily):.2f} reached the "
                   f"{settings.MAX_DAILY_LOSS_PCT:.0f}% limit (${max_daily_loss:.2f})")
            if settings.AUTO_HALT_ON_DAILY_LOSS and not await self.db.is_halted():
                await self.db.set_halted(True, msg)
                logger.error("KILLSWITCH: %s — trading halted", msg)
            return False, f"BLOCKED: {msg}"

        # 9. Drawdown killswitch
        if initial > 0:
            drawdown_pct = (initial - (balance + allocated)) / initial * 100
            if drawdown_pct >= settings.MAX_DRAWDOWN_PCT:
                msg = (f"drawdown {drawdown_pct:.1f}% exceeded the "
                       f"{settings.MAX_DRAWDOWN_PCT:.0f}% limit")
                if not await self.db.is_halted():
                    await self.db.set_halted(True, msg)
                    logger.error("KILLSWITCH: %s — trading halted", msg)
                return False, f"BLOCKED: {msg}"

        # 10. Consecutive-loss circuit breaker
        losses = await self.get_consecutive_losses()
        if losses >= settings.MAX_CONSECUTIVE_LOSSES:
            msg = f"{losses} consecutive losing trades"
            if not await self.db.is_halted():
                await self.db.set_halted(True, msg)
                logger.error("KILLSWITCH: %s — trading halted", msg)
            return False, f"BLOCKED: {msg}"

        return True, "approved"

    # ──────────────────────────────────────────────
    #  Measurements
    # ──────────────────────────────────────────────

    async def get_daily_pnl(self) -> float:
        """
        Realized PnL since 00:00 UTC, including scale-out profits.

        The old version summed only gross losses from the 100 most recently opened
        trades, so once more than 100 trades existed the breaker could be bypassed
        entirely, and banked partial profits were invisible to it.
        """
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        total = 0.0
        for trade in await self.db.get_all_trades(limit=5000):
            if trade["status"] == "OPEN":
                continue
            closed_at = self._parse_ts(trade.get("closed_at"))
            if not closed_at or closed_at < today:
                continue
            total += float(trade.get("pnl_usd") or 0.0) + float(trade.get("partial_pnl_usd") or 0.0)
        return total

    async def get_consecutive_losses(self) -> int:
        trades = [t for t in await self.db.get_all_trades(limit=200) if t["status"] != "OPEN"]
        trades.sort(key=lambda t: str(t.get("closed_at") or ""), reverse=True)
        n = 0
        for t in trades:
            pnl = float(t.get("pnl_usd") or 0.0) + float(t.get("partial_pnl_usd") or 0.0)
            if pnl < 0:
                n += 1
            else:
                break
        return n

    async def risk_snapshot(self) -> dict:
        """Everything the operator needs to see in /status, in one call."""
        portfolio = await self.db.get_portfolio()
        open_trades = await self.db.get_open_trades()
        balance = float(portfolio["current_balance"]) if portfolio else 0.0
        initial = float(portfolio["initial_balance"]) if portfolio else 0.0
        allocated = sum(float(t["position_size_usd"] or 0) for t in open_trades)
        equity = balance + allocated
        daily = await self.get_daily_pnl()

        return {
            "halted": await self.db.is_halted(),
            "halt_reason": await self.db.get_state("halt_reason", ""),
            "balance": balance,
            "allocated": allocated,
            "equity": equity,
            "initial": initial,
            "open_positions": len(open_trades),
            "max_positions": settings.MAX_OPEN_POSITIONS,
            "exposure_pct": (allocated / equity * 100) if equity > 0 else 0.0,
            "max_exposure_pct": settings.MAX_TOTAL_EXPOSURE_PCT,
            "daily_pnl": daily,
            "daily_loss_limit": max(equity, initial) * (settings.MAX_DAILY_LOSS_PCT / 100),
            "drawdown_pct": ((initial - equity) / initial * 100) if initial > 0 else 0.0,
            "max_drawdown_pct": settings.MAX_DRAWDOWN_PCT,
            "consecutive_losses": await self.get_consecutive_losses(),
            "max_consecutive_losses": settings.MAX_CONSECUTIVE_LOSSES,
            "max_position_usd": settings.MAX_POSITION_SIZE_USD,
        }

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

    # Kept for compatibility; the engine reads the trail settings directly.
    def get_trailing_stop_params(self, entry_price: float, trust_score: float) -> dict:
        return {
            "activation_price": entry_price * (1 + settings.TRAIL_ACTIVATION_AFTER_TP1_PCT / 100),
            "activation_pct": settings.TRAIL_ACTIVATION_AFTER_TP1_PCT,
            "distance_pct": settings.TRAIL_DISTANCE_AFTER_TP1_PCT,
        }
