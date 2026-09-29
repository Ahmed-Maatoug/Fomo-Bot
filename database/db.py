"""
FOMO Copy Trading Bot — Database Layer
Async SQLite database for traders, signals, paper trades, and portfolio tracking.
"""

import os
import logging
import aiosqlite
from datetime import datetime, timedelta, timezone

from config.settings import DATABASE_PATH, PRICE_CHECK_INTERVALS

logger = logging.getLogger(__name__)


class Database:
    """Async SQLite database manager for the FOMO Copy Trading Bot."""

    def __init__(self, db_path: str = None):
        self.db_path = db_path or DATABASE_PATH
        # Ensure the parent directory exists
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)

    def _connect(self):
        """Get a database connection context manager."""
        return aiosqlite.connect(self.db_path)

    async def _setup_conn(self, conn):
        """Configure connection settings."""
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")

    # ──────────────────────────────────────────────
    #  Initialization
    # ──────────────────────────────────────────────

    async def init_db(self) -> None:
        """Create all database tables if they don't exist."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.executescript("""
                CREATE TABLE IF NOT EXISTS traders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_user_id TEXT NOT NULL,
                    username TEXT,
                    display_name TEXT,
                    channel_id TEXT NOT NULL,
                    total_signals INTEGER DEFAULT 0,
                    winning_signals INTEGER DEFAULT 0,
                    avg_return_pct REAL DEFAULT 0.0,
                    trust_score REAL DEFAULT 0.0,
                    last_signal_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(telegram_user_id, channel_id)
                );

                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trader_id INTEGER NOT NULL,
                    message_id INTEGER,
                    channel_id TEXT,
                    token_address TEXT NOT NULL,
                    token_symbol TEXT,
                    chain TEXT DEFAULT 'solana',
                    action TEXT DEFAULT 'BUY',
                    entry_price REAL,
                    current_price REAL,
                    price_at_5min REAL,
                    price_at_15min REAL,
                    price_at_1h REAL,
                    price_at_4h REAL,
                    price_at_24h REAL,
                    return_pct_5min REAL,
                    return_pct_15min REAL,
                    return_pct_1h REAL,
                    return_pct_4h REAL,
                    return_pct_24h REAL,
                    is_honeypot BOOLEAN DEFAULT 0,
                    liquidity_usd REAL DEFAULT 0,
                    raw_message TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (trader_id) REFERENCES traders(id)
                );

                CREATE TABLE IF NOT EXISTS paper_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_id INTEGER,
                    trader_id INTEGER NOT NULL,
                    token_address TEXT NOT NULL,
                    token_symbol TEXT,
                    chain TEXT DEFAULT 'solana',
                    action TEXT DEFAULT 'BUY',
                    entry_price REAL NOT NULL,
                    exit_price REAL,
                    position_size_usd REAL NOT NULL,
                    pnl_usd REAL DEFAULT 0,
                    pnl_pct REAL DEFAULT 0,
                    status TEXT DEFAULT 'OPEN',
                    stop_loss_price REAL,
                    take_profit_price REAL,
                    opened_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    closed_at TIMESTAMP,
                    FOREIGN KEY (signal_id) REFERENCES signals(id),
                    FOREIGN KEY (trader_id) REFERENCES traders(id)
                );

                CREATE TABLE IF NOT EXISTS portfolio (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    initial_balance REAL NOT NULL,
                    current_balance REAL NOT NULL,
                    total_trades INTEGER DEFAULT 0,
                    winning_trades INTEGER DEFAULT 0,
                    total_pnl_usd REAL DEFAULT 0,
                    total_pnl_pct REAL DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_signals_trader_id ON signals(trader_id);
                CREATE INDEX IF NOT EXISTS idx_signals_created_at ON signals(created_at);
                CREATE INDEX IF NOT EXISTS idx_paper_trades_status ON paper_trades(status);
                CREATE INDEX IF NOT EXISTS idx_paper_trades_trader_id ON paper_trades(trader_id);
                CREATE INDEX IF NOT EXISTS idx_traders_trust_score ON traders(trust_score);
            """)
            await conn.commit()
            logger.info("Database initialized successfully at %s", self.db_path)

    # ──────────────────────────────────────────────
    #  Traders
    # ──────────────────────────────────────────────

    async def add_trader(self, telegram_user_id: str, username: str, display_name: str, channel_id: str) -> int:
        """Add a new trader. Returns the trader ID."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """INSERT INTO traders (telegram_user_id, username, display_name, channel_id)
                   VALUES (?, ?, ?, ?)""",
                (str(telegram_user_id), username, display_name, str(channel_id))
            )
            await conn.commit()
            logger.info("Added trader: %s (%s) in channel %s", display_name, username, channel_id)
            return cursor.lastrowid

    async def get_trader(self, telegram_user_id: str, channel_id: str) -> dict | None:
        """Get a trader by their Telegram user ID and channel."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                "SELECT * FROM traders WHERE telegram_user_id = ? AND channel_id = ?",
                (str(telegram_user_id), str(channel_id))
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_or_create_trader(self, telegram_user_id: str, username: str, display_name: str, channel_id: str) -> dict:
        """Get an existing trader or create a new one."""
        trader = await self.get_trader(telegram_user_id, channel_id)
        if trader:
            return trader
        trader_id = await self.add_trader(telegram_user_id, username, display_name, channel_id)
        return {
            "id": trader_id,
            "telegram_user_id": str(telegram_user_id),
            "username": username,
            "display_name": display_name,
            "channel_id": str(channel_id),
            "total_signals": 0,
            "winning_signals": 0,
            "avg_return_pct": 0.0,
            "trust_score": 0.0,
            "last_signal_at": None,
            "created_at": datetime.now(timezone.utc).isoformat()
        }

    async def get_all_traders(self) -> list[dict]:
        """Get all tracked traders, sorted by trust score descending."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                "SELECT * FROM traders ORDER BY trust_score DESC"
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def update_trader_stats(self, trader_id: int, total_signals: int, winning_signals: int,
                                   avg_return_pct: float, trust_score: float) -> None:
        """Update a trader's performance statistics."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """UPDATE traders
                   SET total_signals = ?, winning_signals = ?, avg_return_pct = ?,
                       trust_score = ?
                   WHERE id = ?""",
                (total_signals, winning_signals, avg_return_pct, trust_score, trader_id)
            )
            await conn.commit()

    # ──────────────────────────────────────────────
    #  Signals
    # ──────────────────────────────────────────────

    async def add_signal(self, trader_id: int, message_id: int, channel_id: str,
                          token_address: str, token_symbol: str, chain: str, action: str,
                          entry_price: float, is_honeypot: bool, liquidity_usd: float,
                          raw_message: str) -> int:
        """Record a new trading signal. Returns signal ID."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """INSERT INTO signals (trader_id, message_id, channel_id, token_address,
                   token_symbol, chain, action, entry_price, is_honeypot, liquidity_usd, raw_message)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (trader_id, message_id, str(channel_id), token_address, token_symbol,
                 chain, action, entry_price, int(is_honeypot), liquidity_usd, raw_message)
            )
            # Update the trader's last_signal_at and increment total_signals
            await conn.execute(
                """UPDATE traders SET last_signal_at = CURRENT_TIMESTAMP,
                   total_signals = total_signals + 1
                   WHERE id = ?""",
                (trader_id,)
            )
            await conn.commit()
            logger.info("Recorded signal #%d: %s %s (%s) at $%.8f",
                        cursor.lastrowid, action, token_symbol, chain, entry_price)
            return cursor.lastrowid

    async def get_signal(self, signal_id: int) -> dict | None:
        """Get a signal by ID."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute("SELECT * FROM signals WHERE id = ?", (signal_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_trader_signals(self, trader_id: int, limit: int = 50) -> list[dict]:
        """Get signals for a specific trader, most recent first."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                "SELECT * FROM signals WHERE trader_id = ? ORDER BY created_at DESC LIMIT ?",
                (trader_id, limit)
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_signals_needing_price_update(self) -> list[dict]:
        """
        Get signals that need price updates based on elapsed time.
        A signal needs updating if enough time has passed for a price checkpoint
        but that checkpoint's price field is still NULL.
        """
        now = datetime.now(timezone.utc)
        results = []

        async with self._connect() as conn:
            await self._setup_conn(conn)
            # Get all signals that have at least one NULL price field and a valid entry price
            cursor = await conn.execute(
                """SELECT * FROM signals
                   WHERE entry_price IS NOT NULL AND entry_price > 0
                     AND (
                       price_at_5min IS NULL OR
                       price_at_15min IS NULL OR
                       price_at_1h IS NULL OR
                       price_at_4h IS NULL OR
                       price_at_24h IS NULL
                     )
                   ORDER BY created_at DESC"""
            )
            rows = await cursor.fetchall()

            # Map interval seconds to field names
            interval_map = {
                300: ("price_at_5min", "return_pct_5min"),
                900: ("price_at_15min", "return_pct_15min"),
                3600: ("price_at_1h", "return_pct_1h"),
                14400: ("price_at_4h", "return_pct_4h"),
                86400: ("price_at_24h", "return_pct_24h"),
            }

            for row in rows:
                signal = dict(row)
                created_at_str = signal["created_at"]
                try:
                    # Parse the created_at timestamp
                    if isinstance(created_at_str, str):
                        # Try multiple formats
                        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S%z"):
                            try:
                                created_at = datetime.strptime(created_at_str, fmt)
                                if created_at.tzinfo is None:
                                    created_at = created_at.replace(tzinfo=timezone.utc)
                                break
                            except ValueError:
                                continue
                        else:
                            continue
                    else:
                        continue

                    elapsed = (now - created_at).total_seconds()

                    # Determine which fields need updating
                    fields_to_update = []
                    for interval_secs, (price_field, return_field) in interval_map.items():
                        if elapsed >= interval_secs and signal.get(price_field) is None:
                            fields_to_update.append({
                                "interval": interval_secs,
                                "price_field": price_field,
                                "return_field": return_field,
                            })

                    if fields_to_update:
                        signal["fields_to_update"] = fields_to_update
                        results.append(signal)

                except Exception as e:
                    logger.warning("Error parsing signal %d created_at: %s", signal["id"], e)
                    continue

        logger.debug("Found %d signals needing price updates", len(results))
        return results

    async def update_signal_prices(self, signal_id: int, **prices) -> None:
        """
        Update price fields for a signal.
        Accepts keyword args like: price_at_5min=1.23, return_pct_5min=5.5
        """
        if not prices:
            return

        set_clauses = []
        values = []
        for key, value in prices.items():
            set_clauses.append(f"{key} = ?")
            values.append(value)

        values.append(signal_id)
        sql = f"UPDATE signals SET {', '.join(set_clauses)} WHERE id = ?"

        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(sql, values)
            await conn.commit()

    # ──────────────────────────────────────────────
    #  Paper Trades
    # ──────────────────────────────────────────────

    async def add_paper_trade(self, signal_id: int, trader_id: int, token_address: str,
                               token_symbol: str, chain: str, entry_price: float,
                               position_size_usd: float, stop_loss_price: float,
                               take_profit_price: float) -> int:
        """Record a new paper trade. Returns trade ID."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """INSERT INTO paper_trades (signal_id, trader_id, token_address, token_symbol,
                   chain, entry_price, position_size_usd, stop_loss_price, take_profit_price)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (signal_id, trader_id, token_address, token_symbol, chain,
                 entry_price, position_size_usd, stop_loss_price, take_profit_price)
            )
            await conn.commit()
            logger.info("Opened paper trade #%d: %s %s at $%.8f (size: $%.2f, SL: $%.8f, TP: $%.8f)",
                        cursor.lastrowid, token_symbol, chain, entry_price,
                        position_size_usd, stop_loss_price, take_profit_price)
            return cursor.lastrowid

    async def get_open_trades(self) -> list[dict]:
        """Get all open paper trades."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """SELECT pt.*, t.username, t.display_name, t.trust_score as trader_trust_score
                   FROM paper_trades pt
                   LEFT JOIN traders t ON pt.trader_id = t.id
                   WHERE pt.status = 'OPEN'
                   ORDER BY pt.opened_at DESC"""
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_all_trades(self, limit: int = 50) -> list[dict]:
        """Get all paper trades (open and closed), most recent first."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """SELECT pt.*, t.username, t.display_name, t.trust_score as trader_trust_score
                   FROM paper_trades pt
                   LEFT JOIN traders t ON pt.trader_id = t.id
                   ORDER BY pt.opened_at DESC LIMIT ?""",
                (limit,)
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def close_paper_trade(self, trade_id: int, exit_price: float, pnl_usd: float,
                                 pnl_pct: float, status: str) -> None:
        """Close a paper trade with results."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """UPDATE paper_trades
                   SET exit_price = ?, pnl_usd = ?, pnl_pct = ?, status = ?,
                       closed_at = CURRENT_TIMESTAMP
                   WHERE id = ?""",
                (exit_price, pnl_usd, pnl_pct, status, trade_id)
            )
            await conn.commit()
            logger.info("Closed trade #%d: status=%s, PnL=$%.2f (%.2f%%)",
                        trade_id, status, pnl_usd, pnl_pct)

    # ──────────────────────────────────────────────
    #  Portfolio
    # ──────────────────────────────────────────────

    async def get_portfolio(self) -> dict | None:
        """Get the current portfolio state."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                "SELECT * FROM portfolio ORDER BY id DESC LIMIT 1"
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def init_portfolio(self, initial_balance: float) -> None:
        """Initialize the portfolio if it doesn't exist."""
        existing = await self.get_portfolio()
        if existing:
            logger.info("Portfolio already exists with balance: $%.2f", existing["current_balance"])
            return

        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """INSERT INTO portfolio (initial_balance, current_balance)
                   VALUES (?, ?)""",
                (initial_balance, initial_balance)
            )
            await conn.commit()
            logger.info("Portfolio initialized with $%.2f", initial_balance)

    async def update_portfolio(self, current_balance: float, total_trades: int,
                                winning_trades: int, total_pnl_usd: float,
                                total_pnl_pct: float) -> None:
        """Update the portfolio statistics."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            # Get the portfolio ID
            cursor = await conn.execute("SELECT id FROM portfolio ORDER BY id DESC LIMIT 1")
            row = await cursor.fetchone()
            if not row:
                logger.error("Cannot update portfolio: not initialized")
                return

            await conn.execute(
                """UPDATE portfolio
                   SET current_balance = ?, total_trades = ?, winning_trades = ?,
                       total_pnl_usd = ?, total_pnl_pct = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE id = ?""",
                (current_balance, total_trades, winning_trades, total_pnl_usd, total_pnl_pct, row["id"])
            )
            await conn.commit()

    # ──────────────────────────────────────────────
    #  Utility / Stats
    # ──────────────────────────────────────────────

    async def get_trade_stats(self) -> dict:
        """Get overall trading statistics."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            # Total / winning trades
            cursor = await conn.execute(
                "SELECT COUNT(*) as total, SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END) as winning "
                "FROM paper_trades WHERE status != 'OPEN'"
            )
            row = await cursor.fetchone()
            total = row["total"] or 0
            winning = row["winning"] or 0

            # Best / worst trades
            cursor = await conn.execute(
                "SELECT MAX(pnl_pct) as best, MIN(pnl_pct) as worst, "
                "SUM(pnl_usd) as total_pnl FROM paper_trades WHERE status != 'OPEN'"
            )
            row = await cursor.fetchone()

            return {
                "total_trades": total,
                "winning_trades": winning,
                "win_rate": (winning / total * 100) if total > 0 else 0,
                "best_trade_pct": row["best"] or 0,
                "worst_trade_pct": row["worst"] or 0,
                "total_pnl_usd": row["total_pnl"] or 0,
            }

    async def get_signal_count(self) -> int:
        """Get total number of tracked signals."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute("SELECT COUNT(*) as cnt FROM signals")
            row = await cursor.fetchone()
            return row["cnt"] or 0

    async def get_trader_count(self) -> int:
        """Get total number of tracked traders."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute("SELECT COUNT(*) as cnt FROM traders")
            row = await cursor.fetchone()
            return row["cnt"] or 0
