"""
FOMO Copy Trading Bot — Risk Manager
Designed for consistent profitability with strict rules:
- Minimum 1:2 risk/reward ratio on every trade
- Position sizing based on Kelly-inspired formula
- Max risk per trade: 2% of portfolio
- Max daily loss: 8% of portfolio
- Trailing stops to lock in profits
- Position timeout after 6 hours
"""

import logging
from datetime import datetime, timezone, timedelta

from database.db import Database
from config import settings

logger = logging.getLogger(__name__)


class RiskManager:
    """
    Professional risk management for the FOMO Copy Trading Bot.
    
    Key principles:
    1. Never risk more than 2% of portfolio on a single trade
    2. Minimum risk/reward ratio of 1:2.5 (risk $1 to make $2.50)
    3. Position size scales with trader confidence
    4. Trailing stops lock in profits automatically
    5. Daily loss limit prevents emotional overtrading
    6. Time-based exits for stale positions
    """

    def __init__(self, db: Database):
        self.db = db

    def calculate_position_size(self, trust_score: float, current_balance: float) -> float:
        """
        Calculate position size using risk-based sizing.
        
        Instead of just % of balance, we calculate based on:
        - Max risk per trade (2% of balance) 
        - Stop loss distance
        - Trust score scaling
        
        This ensures we never lose more than 2% on any single trade.
        """
        # Max we're willing to LOSE on this trade (2% of balance)
        max_risk_usd = current_balance * (settings.MAX_RISK_PER_TRADE_PCT / 100)
        
        # Get the SL distance for this trust level
        sl_pct = self._get_sl_percentage(trust_score)
        
        # Position size = max_risk / sl_distance
        # If SL is 10%, and max risk is $2, position = $2 / 0.10 = $20
        position_size = max_risk_usd / (sl_pct / 100) if sl_pct > 0 else 0

        # Cap at max position size (5% of balance)
        max_position = current_balance * (settings.MAX_POSITION_SIZE_PCT / 100)
        position_size = min(position_size, max_position)

        # Scale down by trust score tier
        if trust_score >= 90:
            multiplier = 1.0      # Full size for elite traders
        elif trust_score >= 80:
            multiplier = 0.75     # 75% for very good traders
        elif trust_score >= 70:
            multiplier = 0.50     # 50% for good traders
        elif trust_score >= 60:
            multiplier = 0.35     # 35% for decent traders
        else:
            multiplier = 0.0     # Don't trade unproven traders

        final_size = round(position_size * multiplier, 2)

        # Minimum viable position ($1)
        if 0 < final_size < 1.0:
            final_size = 1.0

        logger.info(
            "Position sizing: balance=$%.2f, max_risk=$%.2f, sl=%.1f%%, "
            "raw=$%.2f, trust=%.0f, multiplier=%.2f, final=$%.2f",
            current_balance, max_risk_usd, sl_pct, position_size,
            trust_score, multiplier, final_size
        )

        return final_size

    async def should_take_trade(self, signal: dict, safety_check: dict, 
                                 trust_score: float, trader_total_signals: int) -> tuple[bool, str]:
        """
        Multi-layer trade validation. ALL checks must pass.
        """
        # 1. Token safety (honeypot, liquidity)
        if safety_check.get("is_honeypot", False):
            return False, "Rejected: HONEYPOT DETECTED - would lose all funds"

        if not safety_check.get("is_safe", False):
            reasons = safety_check.get("reasons", [])
            return False, f"Rejected: Token failed safety check - {', '.join(reasons)}"

        if safety_check.get("risk_level") == "HIGH":
            return False, "Rejected: HIGH risk token"

        # 2. Minimum trader history
        if trader_total_signals < settings.MIN_SIGNALS_FOR_SCORING:
            return False, (
                f"Rejected: Trader needs {settings.MIN_SIGNALS_FOR_SCORING} signals "
                f"(has {trader_total_signals}). Tracking for scoring..."
            )

        # 3. Minimum trust score
        if trust_score < settings.MIN_TRUST_SCORE_TO_COPY:
            return False, (
                f"Rejected: Trust score {trust_score:.1f} < {settings.MIN_TRUST_SCORE_TO_COPY} minimum. "
                f"Tracking only."
            )

        # 4. Max open positions
        open_trades = await self.db.get_open_trades()
        if len(open_trades) >= settings.MAX_OPEN_POSITIONS:
            return False, f"Rejected: Max {settings.MAX_OPEN_POSITIONS} positions already open"

        # 5. No duplicate token positions
        token_addr = signal.get("token_address", "")
        for t in open_trades:
            if t.get("token_address") == token_addr:
                return False, "Rejected: Already holding this token"

        # 6. Daily loss limit
        daily_loss = await self._get_daily_loss()
        portfolio = await self.db.get_portfolio()
        initial = portfolio["initial_balance"] if portfolio else 100
        max_daily_loss = initial * (settings.MAX_DAILY_LOSS_PCT / 100)

        if abs(daily_loss) >= max_daily_loss:
            return False, (
                f"Rejected: Daily loss limit reached "
                f"(lost ${abs(daily_loss):.2f} / ${max_daily_loss:.2f} max)"
            )

        # 7. Sufficient balance
        current_balance = portfolio["current_balance"] if portfolio else 100
        min_trade_size = 1.0  # $1 minimum
        if current_balance < min_trade_size:
            return False, "Rejected: Insufficient balance"

        return True, "Approved: All risk checks passed"

    def get_stop_loss_price(self, entry_price: float, trust_score: float) -> float:
        """
        Dynamic stop loss - tighter for better traders (they're more reliable).
        Always ensures minimum 1:2.5 R:R when paired with take profit.
        """
        sl_pct = self._get_sl_percentage(trust_score)
        return entry_price * (1 - sl_pct / 100)

    def get_take_profit_price(self, entry_price: float, trust_score: float) -> float:
        """
        Take profit target. Ensures minimum 1:2.5 risk/reward ratio.
        Higher trust = higher targets (these traders' calls tend to run more).
        """
        sl_pct = self._get_sl_percentage(trust_score)

        # TP must be at least 2.5x the SL distance for positive expectancy
        # With 50% win rate and 1:2.5 R:R, you profit over time:
        #   Expected value = 0.5 * 2.5 - 0.5 * 1 = +0.75 per unit risked
        if trust_score >= 90:
            tp_pct = sl_pct * 4.0    # 1:4 R:R for elite traders (let winners run)
        elif trust_score >= 80:
            tp_pct = sl_pct * 3.5    # 1:3.5 R:R
        elif trust_score >= 70:
            tp_pct = sl_pct * 3.0    # 1:3 R:R
        elif trust_score >= 60:
            tp_pct = sl_pct * 2.5    # 1:2.5 R:R minimum
        else:
            tp_pct = sl_pct * 2.5

        return entry_price * (1 + tp_pct / 100)

    def get_trailing_stop_params(self, entry_price: float, trust_score: float) -> dict:
        """
        Calculate trailing stop parameters.
        
        How trailing stops work:
        1. Initially, SL is fixed at the calculated level
        2. When price rises by `activation_pct`, trailing begins
        3. SL moves up, always staying `distance_pct` below the highest price
        4. If price reverses and hits the trailing SL, position closes at a profit
        
        This locks in profits while letting winners run.
        """
        activation_pct = settings.TRAILING_STOP_ACTIVATION_PCT
        distance_pct = settings.TRAILING_STOP_DISTANCE_PCT

        # Better traders get tighter trails (more confident the move is real)
        if trust_score >= 90:
            distance_pct = 4.0
        elif trust_score >= 80:
            distance_pct = 5.0
        elif trust_score >= 70:
            distance_pct = 6.0

        return {
            "activation_price": entry_price * (1 + activation_pct / 100),
            "activation_pct": activation_pct,
            "distance_pct": distance_pct,
        }

    # ──────────────────────────────────────────────
    #  Private helpers
    # ──────────────────────────────────────────────

    def _get_sl_percentage(self, trust_score: float) -> float:
        """Get stop loss percentage based on trust score tier."""
        if trust_score >= 90:
            return 8       # Elite: tight SL, they rarely give bad calls
        elif trust_score >= 80:
            return 10      # Very good: reasonably tight
        elif trust_score >= 70:
            return 12      # Good: moderate SL
        elif trust_score >= 60:
            return 15      # Decent: wider SL, less confidence
        else:
            return settings.DEFAULT_STOP_LOSS_PCT

    async def _get_daily_loss(self) -> float:
        """Calculate total realized loss for today."""
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

        all_trades = await self.db.get_all_trades(limit=100)
        daily_loss = 0.0

        for trade in all_trades:
            if trade["status"] == "OPEN":
                continue

            closed_at = trade.get("closed_at")
            if not closed_at:
                continue

            try:
                if isinstance(closed_at, str):
                    try:
                        close_time = datetime.fromisoformat(closed_at.replace('Z', '+00:00'))
                    except ValueError:
                        close_time = datetime.strptime(closed_at, "%Y-%m-%d %H:%M:%S")
                        close_time = close_time.replace(tzinfo=timezone.utc)
                else:
                    close_time = closed_at

                if close_time.tzinfo is None:
                    close_time = close_time.replace(tzinfo=timezone.utc)

                if close_time >= today_start and trade["pnl_usd"] < 0:
                    daily_loss += trade["pnl_usd"]
            except Exception:
                continue

        return daily_loss
