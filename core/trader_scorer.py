import logging
import statistics
from datetime import datetime, timezone
from database.db import Database
from core.market_data import MarketData
from config import settings

logger = logging.getLogger(__name__)

class TraderScorer:
    def __init__(self, db: Database):
        self.db = db

    async def calculate_trust_score(self, trader_id: int) -> float:
        """Calculate trust score (0-100) for a trader based on their signal history."""
        signals = await self.db.get_trader_signals(trader_id, limit=100)
        
        # Filter signals that have price data (e.g. return_pct_1h)
        scored_signals = [s for s in signals if s.get("return_pct_1h") is not None]
        
        if len(scored_signals) < settings.MIN_SIGNALS_FOR_SCORING:
            return 0.0
            
        total = len(scored_signals)
        winning = sum(1 for s in scored_signals if s["return_pct_1h"] > 0)
        
        win_rate_score = (winning / total) * 100
        
        returns = [s["return_pct_1h"] for s in scored_signals]
        avg_return = sum(returns) / total
        
        # Clamp between -50 and 200, then map to 0-100
        clamped_return = max(-50, min(200, avg_return))
        avg_return_score = ((clamped_return + 50) / 250) * 100
        
        if total > 1:
            std_dev = statistics.stdev(returns)
        else:
            std_dev = 0
            
        consistency_score = max(0, 100 - min(100, std_dev))
        
        # Recency score based on the last signal time (from all signals, not just scored)
        last_signal = signals[0] if signals else None
        recency_score = 20
        if last_signal and last_signal.get("created_at"):
            try:
                if isinstance(last_signal["created_at"], str):
                    try:
                        last_time = datetime.fromisoformat(last_signal["created_at"].replace('Z', '+00:00'))
                    except ValueError:
                        last_time = datetime.strptime(last_signal["created_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                else:
                    last_time = last_signal["created_at"]
                    
                if last_time.tzinfo is None:
                    last_time = last_time.replace(tzinfo=timezone.utc)
                    
                now = datetime.now(timezone.utc)
                diff = (now - last_time).total_seconds()
                
                if diff < 86400:     # 24h
                    recency_score = 100
                elif diff < 259200:  # 3d
                    recency_score = 80
                elif diff < 604800:  # 7d
                    recency_score = 60
                elif diff < 2592000: # 30d
                    recency_score = 40
            except Exception as e:
                logger.error(f"Error parsing date for recency score: {e}")
                
        trust = (win_rate_score * settings.TRUST_SCORE_WIN_RATE_WEIGHT +
                 avg_return_score * settings.TRUST_SCORE_AVG_RETURN_WEIGHT +
                 consistency_score * settings.TRUST_SCORE_CONSISTENCY_WEIGHT +
                 recency_score * settings.TRUST_SCORE_RECENCY_WEIGHT)
                 
        return round(trust, 2)

    async def get_trader_stats(self, trader_id: int) -> dict:
        """Get comprehensive performance stats for a trader."""
        signals = await self.db.get_trader_signals(trader_id, limit=100)
        scored_signals = [s for s in signals if s.get("return_pct_1h") is not None]
        
        total_signals = len(signals)
        signals_with_data = len(scored_signals)
        
        if signals_with_data == 0:
            return {
                "total_signals": total_signals,
                "signals_with_data": 0,
                "winning_signals": 0,
                "win_rate": 0.0,
                "avg_return_pct": 0.0,
                "best_return": 0.0,
                "worst_return": 0.0,
                "consistency_score": 0.0,
                "recency_score": 0.0,
                "trust_score": 0.0
            }
            
        winning = sum(1 for s in scored_signals if s["return_pct_1h"] > 0)
        win_rate = (winning / signals_with_data) * 100
        returns = [s["return_pct_1h"] for s in scored_signals]
        avg_return = sum(returns) / signals_with_data
        
        if signals_with_data > 1:
            std_dev = statistics.stdev(returns)
        else:
            std_dev = 0
            
        consistency_score = max(0, 100 - min(100, std_dev))
        
        return {
            "total_signals": total_signals,
            "signals_with_data": signals_with_data,
            "winning_signals": winning,
            "win_rate": round(win_rate, 2),
            "avg_return_pct": round(avg_return, 2),
            "best_return": round(max(returns), 2),
            "worst_return": round(min(returns), 2),
            "consistency_score": round(consistency_score, 2),
            "recency_score": 0.0,
            "trust_score": await self.calculate_trust_score(trader_id)
        }

    async def update_all_signal_prices(self, market_data: MarketData) -> int:
        """Fetch current prices for signals that need updates and fill in time-based checkpoints."""
        signals = await self.db.get_signals_needing_price_update()
        count = 0
        now = datetime.now(timezone.utc)
        
        for sig in signals:
            try:
                # Use pre-computed fields_to_update from the DB method
                fields_to_update = sig.get("fields_to_update", [])
                if not fields_to_update:
                    continue

                # Fetch price
                price_data = await market_data.get_token_price(sig["token_address"], sig.get("chain", "solana"))
                if not price_data:
                    continue
                    
                current_price = price_data["price_usd"]
                entry_price = sig.get("entry_price")
                if not entry_price or entry_price <= 0:
                    continue
                    
                return_pct = ((current_price - entry_price) / entry_price) * 100
                
                update_kwargs = {"current_price": current_price}
                
                for field_info in fields_to_update:
                    update_kwargs[field_info["price_field"]] = current_price
                    update_kwargs[field_info["return_field"]] = return_pct

                await self.db.update_signal_prices(sig["id"], **update_kwargs)
                count += 1
                    
            except Exception as e:
                logger.error(f"Error updating price for signal {sig.get('id')}: {e}")
                
        return count

    async def update_all_trader_scores(self) -> None:
        """Recalculate trust scores for all traders."""
        traders = await self.db.get_all_traders()
        for t in traders:
            stats = await self.get_trader_stats(t["id"])
            await self.db.update_trader_stats(
                trader_id=t["id"],
                total_signals=stats["total_signals"],
                winning_signals=stats["winning_signals"],
                avg_return_pct=stats["avg_return_pct"],
                trust_score=stats["trust_score"]
            )
