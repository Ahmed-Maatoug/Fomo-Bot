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
        # Without this, two concurrent writers (the 5s position loop vs the 3min scan
        # loop vs a Telegram command) raise "database is locked", which the caller
        # catches and then sleeps 30s on — silently suspending stop-loss enforcement.
        await conn.execute("PRAGMA busy_timeout=15000")
        await conn.execute("PRAGMA synchronous=NORMAL")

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

            # Migrations for existing databases
            migrations = [
                "ALTER TABLE traders ADD COLUMN consecutive_losses INTEGER DEFAULT 0",
                "ALTER TABLE traders ADD COLUMN cooldown_until TIMESTAMP",
                "ALTER TABLE paper_trades ADD COLUMN is_scaled_out BOOLEAN DEFAULT 0",
                # When the most recent tier banked. The stale-position rule needs to
                # know how long a position has sat WITHOUT advancing a tier, which is
                # not the same as how long it has been open.
                "ALTER TABLE paper_trades ADD COLUMN last_scale_at TIMESTAMP",
                "ALTER TABLE paper_trades ADD COLUMN partial_pnl_usd REAL DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN is_live BOOLEAN DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN tx_hash TEXT",
                "ALTER TABLE paper_trades ADD COLUMN exit_tx_hash TEXT",
                "ALTER TABLE paper_trades ADD COLUMN tokens_held REAL DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN wallet_id INTEGER",
                """CREATE TABLE IF NOT EXISTS managed_wallets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_name TEXT NOT NULL,
                    chain TEXT DEFAULT 'solana',
                    address TEXT NOT NULL,
                    private_key TEXT,
                    allocated_capital REAL DEFAULT 50.0,
                    trading_mode TEXT DEFAULT 'PAPER',
                    is_active BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )""",
                "ALTER TABLE managed_wallets ADD COLUMN trading_mode TEXT DEFAULT 'PAPER'",

                # ---- v3: realized-fill accounting, exit retry bookkeeping, audit ledger ----
                # The old schema had no place to store what a swap ACTUALLY did, so every
                # price/PnL figure was a model of the trade rather than the trade itself.
                "ALTER TABLE paper_trades ADD COLUMN tokens_held_raw INTEGER DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN usd_spent REAL DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN usd_received REAL DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN fees_sol REAL DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN exit_attempts INTEGER DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN last_exit_error TEXT",
                "ALTER TABLE paper_trades ADD COLUMN highest_price REAL DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN trader_handle TEXT",
                # The whale's OWN position size, so a later sell alert can be judged as
                # a full exit vs a small trim. Comparing their sell against OUR position
                # size is meaningless: they trade in thousands, we trade in tens.
                "ALTER TABLE paper_trades ADD COLUMN whale_entry_usd REAL DEFAULT 0",
                "ALTER TABLE paper_trades ADD COLUMN needs_reconcile INTEGER DEFAULT 0",

                # Append-only money ledger. Every credit/debit to the portfolio is
                # recorded here, so a lost update becomes detectable instead of
                # invisible — the previous design had no way to reconstruct anything.
                """CREATE TABLE IF NOT EXISTS ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_id INTEGER,
                    event TEXT NOT NULL,
                    delta_usd REAL DEFAULT 0,
                    balance_after REAL,
                    detail TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )""",
                "CREATE INDEX IF NOT EXISTS idx_ledger_trade ON ledger(trade_id)",
                "CREATE INDEX IF NOT EXISTS idx_ledger_created ON ledger(created_at)",

                # Bot-level runtime state (halt flag, counters) that must survive restarts.
                """CREATE TABLE IF NOT EXISTS bot_state (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )""",
                "CREATE INDEX IF NOT EXISTS idx_trades_opened ON paper_trades(opened_at)",

                # Trader scout: our OWN measured record of every trader seen closing a
                # position in the alert feed. Free to collect (sell alerts carry a signed
                # realizedPnlUsd) and a stronger quality signal than leaderboard rank,
                # because it is what we watched them actually do.
                """CREATE TABLE IF NOT EXISTS trader_observations (
                    handle TEXT PRIMARY KEY,
                    closes INTEGER DEFAULT 0,
                    wins INTEGER DEFAULT 0,
                    losses INTEGER DEFAULT 0,
                    gross_win_usd REAL DEFAULT 0,
                    gross_loss_usd REAL DEFAULT 0,
                    realized_usd REAL DEFAULT 0,
                    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )""",
                "CREATE INDEX IF NOT EXISTS idx_obs_realized ON trader_observations(realized_usd)",
            ]
            for mig in migrations:
                try:
                    await conn.execute(mig)
                    await conn.commit()
                except Exception as e:
                    msg = str(e).lower()
                    # "duplicate column" / "already exists" are the expected no-ops.
                    if "duplicate column" not in msg and "already exists" not in msg:
                        logger.warning("Migration skipped (%s): %s", mig.split("\n")[0][:60], e)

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
                               take_profit_price: float, is_live: bool = False,
                               tx_hash: str = None, tokens_held: float = 0.0,
                               wallet_id: int = None) -> int:
        """Record a new paper/live trade. Returns trade ID."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """INSERT INTO paper_trades (signal_id, trader_id, token_address, token_symbol,
                   chain, entry_price, position_size_usd, stop_loss_price, take_profit_price,
                   is_live, tx_hash, tokens_held, wallet_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (signal_id, trader_id, token_address, token_symbol, chain,
                 entry_price, position_size_usd, stop_loss_price, take_profit_price,
                 1 if is_live else 0, tx_hash, tokens_held, wallet_id)
            )
            await conn.commit()
            tag = "LIVE" if is_live else "PAPER"
            logger.info("Opened %s trade #%d: %s %s at $%.8f (size: $%.2f, SL: $%.8f, TP: $%.8f%s)",
                        tag, cursor.lastrowid, token_symbol, chain, entry_price,
                        position_size_usd, stop_loss_price, take_profit_price,
                        f", tx={tx_hash[:12]}..." if tx_hash else "")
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
                                 pnl_pct: float, status: str, exit_tx_hash: str = None,
                                 usd_received: float = None, fees_sol: float = 0.0,
                                 credit_balance: bool = True) -> dict | None:
        """
        Atomically settle a trade: close the row, credit the portfolio, recompute
        lifetime stats and write a ledger entry — all in ONE transaction.

        Returns the settlement dict, or None if the trade was not OPEN.

        Two bugs are fixed by that return value and the `status = 'OPEN'` guard:
          * double-credit race — the 5s position loop and a Telegram /close could both
            settle the same trade and credit the portfolio twice. Now the second caller
            sees None and does nothing.
          * the old code credited the balance from a separate read-modify-write in
            Python, so a concurrent write could silently lose the update.

        `usd_received` is the REALIZED proceeds from the on-chain sell. When present it
        is the source of truth for the credit; otherwise we fall back to the modelled
        position_size + pnl (paper mode).
        """
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await conn.execute(
                    "SELECT * FROM paper_trades WHERE id = ? AND status = 'OPEN'", (trade_id,)
                )
                row = await cur.fetchone()
                if not row:
                    await conn.execute("ROLLBACK")
                    logger.info("close_paper_trade: trade #%d is not OPEN — ignoring duplicate settle",
                                trade_id)
                    return None
                trade = dict(row)

                await conn.execute(
                    """UPDATE paper_trades
                       SET exit_price = ?, pnl_usd = ?, pnl_pct = ?, status = ?,
                           exit_tx_hash = ?, usd_received = ?,
                           fees_sol = COALESCE(fees_sol, 0) + ?,
                           tokens_held = 0, tokens_held_raw = 0,
                           closed_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (exit_price, pnl_usd, pnl_pct, status, exit_tx_hash,
                     usd_received if usd_received is not None else 0.0,
                     fees_sol or 0.0, trade_id),
                )

                position_size = float(trade.get("position_size_usd") or 0.0)
                if usd_received is not None:
                    credit = float(usd_received)
                else:
                    credit = position_size + float(pnl_usd or 0.0)

                balance_after = None
                if credit_balance:
                    await conn.execute(
                        """UPDATE portfolio SET current_balance = current_balance + ?,
                                                updated_at = CURRENT_TIMESTAMP
                           WHERE id = (SELECT MAX(id) FROM portfolio)""",
                        (credit,),
                    )

                # Recompute lifetime stats over ALL closed trades (no LIMIT — the old
                # code used limit=1000, which turns lifetime totals into a rolling
                # window that shrinks as old wins age out) and INCLUDE partial_pnl_usd,
                # which the old recompute dropped, erasing every scale-out profit.
                cur = await conn.execute(
                    """SELECT COUNT(*) AS n,
                              COALESCE(SUM(CASE WHEN (COALESCE(pnl_usd,0) + COALESCE(partial_pnl_usd,0)) > 0
                                                THEN 1 ELSE 0 END), 0) AS wins,
                              COALESCE(SUM(COALESCE(pnl_usd,0) + COALESCE(partial_pnl_usd,0)), 0) AS pnl
                       FROM paper_trades WHERE status != 'OPEN'"""
                )
                st = dict(await cur.fetchone())

                cur = await conn.execute(
                    "SELECT id, initial_balance, current_balance FROM portfolio ORDER BY id DESC LIMIT 1"
                )
                p = await cur.fetchone()
                if p:
                    p = dict(p)
                    balance_after = p["current_balance"]
                    initial = p["initial_balance"] or 0.0
                    total_pnl = st["pnl"] or 0.0
                    await conn.execute(
                        """UPDATE portfolio
                           SET total_trades = ?, winning_trades = ?, total_pnl_usd = ?,
                               total_pnl_pct = ?, updated_at = CURRENT_TIMESTAMP
                           WHERE id = ?""",
                        (st["n"], st["wins"], total_pnl,
                         (total_pnl / initial * 100) if initial > 0 else 0.0, p["id"]),
                    )

                await conn.execute(
                    """INSERT INTO ledger (trade_id, event, delta_usd, balance_after, detail)
                       VALUES (?, ?, ?, ?, ?)""",
                    (trade_id, f"CLOSE_{status}", credit if credit_balance else 0.0, balance_after,
                     (f"{trade.get('token_symbol')} size=${position_size:.4f} "
                      f"pnl=${float(pnl_usd or 0):.4f} ({float(pnl_pct or 0):.2f}%) "
                      f"realized=${usd_received if usd_received is not None else float('nan'):.4f} "
                      f"tx={exit_tx_hash or '-'}")),
                )

                await conn.execute("COMMIT")
            except Exception:
                try:
                    await conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

        logger.info("Closed trade #%d: status=%s, PnL=$%.4f (%.2f%%) credited=$%.4f%s",
                    trade_id, status, pnl_usd or 0.0, pnl_pct or 0.0, credit,
                    f", exit_tx={exit_tx_hash[:12]}..." if exit_tx_hash else "")
        return {"trade": trade, "credited_usd": credit, "balance_after": balance_after}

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
            await conn.execute("BEGIN IMMEDIATE")
            try:
                # Re-check inside the transaction: two processes racing startup (which
                # has demonstrably happened here — see the 409 getUpdates Conflict)
                # could otherwise both insert, and a second portfolio row would be
                # credited by scale-outs while reads only ever saw the newest.
                cur = await conn.execute("SELECT COUNT(*) AS n FROM portfolio")
                if int(dict(await cur.fetchone())["n"]) > 0:
                    await conn.execute("ROLLBACK")
                    return
                await conn.execute(
                    """INSERT INTO portfolio (initial_balance, current_balance)
                       VALUES (?, ?)""",
                    (initial_balance, initial_balance)
                )
                await conn.execute(
                    """INSERT INTO ledger (event, delta_usd, balance_after, detail)
                       VALUES ('INIT', ?, ?, 'portfolio created')""",
                    (initial_balance, initial_balance),
                )
                await conn.execute("COMMIT")
                logger.info("Portfolio initialized at $%.2f", initial_balance)
            except Exception:
                try:
                    await conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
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

    async def get_daily_stats(self, hours: float = 24.0) -> dict:
        """Get trading performance statistics for the last N hours."""
        async with self._connect() as conn:
            await self._setup_conn(conn)

            time_filter = f"-{int(hours)} hours"
            cursor = await conn.execute(
                """SELECT pt.*, t.username, t.display_name
                   FROM paper_trades pt
                   LEFT JOIN traders t ON pt.trader_id = t.id
                   WHERE pt.status != 'OPEN' AND pt.closed_at >= datetime('now', ?)
                   ORDER BY pt.closed_at DESC""",
                (time_filter,)
            )
            rows = await cursor.fetchall()
            trades = [dict(r) for r in rows]

            cursor = await conn.execute("SELECT COUNT(*) as open_cnt FROM paper_trades WHERE status = 'OPEN'")
            open_row = await cursor.fetchone()
            open_cnt = open_row["open_cnt"] if open_row else 0

            cursor = await conn.execute("SELECT * FROM portfolio ORDER BY id DESC LIMIT 1")
            port_row = await cursor.fetchone()
            portfolio = dict(port_row) if port_row else {
                "initial_balance": 100.0,
                "current_balance": 100.0,
                "total_pnl_usd": 0.0,
                "total_pnl_pct": 0.0
            }

            if not trades:
                return {
                    "total_trades": 0,
                    "winning_trades": 0,
                    "losing_trades": 0,
                    "win_rate": 0.0,
                    "total_pnl_usd": 0.0,
                    "total_volume_usd": 0.0,
                    "best_trade": None,
                    "worst_trade": None,
                    "top_trader": None,
                    "open_positions": open_cnt,
                    "current_balance": portfolio.get("current_balance", 100.0),
                    "initial_balance": portfolio.get("initial_balance", 100.0),
                    "overall_pnl_usd": portfolio.get("total_pnl_usd", 0.0),
                    "overall_pnl_pct": portfolio.get("total_pnl_pct", 0.0),
                    "trades": []
                }

            winning = [t for t in trades if ((t.get("pnl_usd") or 0) + (t.get("partial_pnl_usd") or 0)) > 0]
            losing = [t for t in trades if ((t.get("pnl_usd") or 0) + (t.get("partial_pnl_usd") or 0)) <= 0]
            total_trades = len(trades)
            win_rate = (len(winning) / total_trades * 100) if total_trades > 0 else 0.0

            total_pnl_usd = sum(
                (t.get("pnl_usd") or 0) + (t.get("partial_pnl_usd") or 0)
                for t in trades
            )
            total_volume_usd = sum(t.get("position_size_usd") or 0 for t in trades)

            best_trade = max(trades, key=lambda t: t.get("pnl_pct") or 0, default=None)
            worst_trade = min(trades, key=lambda t: t.get("pnl_pct") or 0, default=None)

            # Calculate trader rankings
            trader_perf = {}
            for t in trades:
                trader_name = t.get("display_name") or t.get("username") or "Elite Trader"
                if trader_name not in trader_perf:
                    trader_perf[trader_name] = {"trades": 0, "wins": 0, "pnl": 0.0}
                trader_perf[trader_name]["trades"] += 1
                t_profit = (t.get("pnl_usd") or 0) + (t.get("partial_pnl_usd") or 0)
                trader_perf[trader_name]["pnl"] += t_profit
                if t_profit > 0:
                    trader_perf[trader_name]["wins"] += 1

            top_trader = None
            if trader_perf:
                sorted_t = sorted(
                    trader_perf.items(),
                    key=lambda item: (item[1]["pnl"], item[1]["wins"]),
                    reverse=True
                )
                top_name, top_stats = sorted_t[0]
                top_trader = {"name": top_name, **top_stats}

            return {
                "total_trades": total_trades,
                "winning_trades": len(winning),
                "losing_trades": len(losing),
                "win_rate": win_rate,
                "total_pnl_usd": total_pnl_usd,
                "total_volume_usd": total_volume_usd,
                "best_trade": best_trade,
                "worst_trade": worst_trade,
                "top_trader": top_trader,
                "open_positions": open_cnt,
                "current_balance": portfolio.get("current_balance", 100.0),
                "initial_balance": portfolio.get("initial_balance", 100.0),
                "overall_pnl_usd": portfolio.get("total_pnl_usd", 0.0),
                "overall_pnl_pct": portfolio.get("total_pnl_pct", 0.0),
                "trades": trades
            }

    # ──────────────────────────────────────────────
    #  Optimizations: Trader Cooldown & Reputation
    # ──────────────────────────────────────────────

    async def record_trader_trade_result(self, trader_id: int, is_win: bool, cooldown_losses: int = 2, cooldown_hours: float = 24.0):
        """Track wins and consecutive losses per trader; auto-cooldown if threshold hit."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute("SELECT consecutive_losses FROM traders WHERE id = ?", (trader_id,))
            row = await cursor.fetchone()
            current_losses = row["consecutive_losses"] if row and row["consecutive_losses"] is not None else 0

            if is_win:
                new_losses = 0
                await conn.execute(
                    "UPDATE traders SET consecutive_losses = 0, cooldown_until = NULL WHERE id = ?",
                    (trader_id,)
                )
            else:
                new_losses = current_losses + 1
                if new_losses >= cooldown_losses:
                    cooldown_until = datetime.now(timezone.utc) + timedelta(hours=cooldown_hours)
                    await conn.execute(
                        "UPDATE traders SET consecutive_losses = ?, cooldown_until = ? WHERE id = ?",
                        (new_losses, cooldown_until.isoformat(), trader_id)
                    )
                    logger.warning("Trader #%d placed on %dh cooldown after %d consecutive losses",
                                   trader_id, int(cooldown_hours), new_losses)
                else:
                    await conn.execute(
                        "UPDATE traders SET consecutive_losses = ? WHERE id = ?",
                        (new_losses, trader_id)
                    )
            await conn.commit()

    async def is_trader_on_cooldown(self, handle: str) -> tuple[bool, str | None]:
        """Check if a trader is currently on cooldown."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                "SELECT cooldown_until, consecutive_losses FROM traders WHERE username = ? OR telegram_user_id = ?",
                (handle, handle)
            )
            row = await cursor.fetchone()
            if not row or not row["cooldown_until"]:
                return False, None

            try:
                cooldown_str = row["cooldown_until"]
                cooldown_time = datetime.fromisoformat(cooldown_str.replace("Z", "+00:00"))
                if cooldown_time.tzinfo is None:
                    cooldown_time = cooldown_time.replace(tzinfo=timezone.utc)

                if datetime.now(timezone.utc) < cooldown_time:
                    return True, cooldown_str
            except Exception:
                pass

            return False, None

    async def is_token_on_cooldown(self, token_address: str, cooldown_hours: float = 24.0) -> tuple[bool, str | None]:
        """Check if a token was recently closed at a loss (Stop-Loss protection). Prevents double losses."""
        time_filter = f"-{int(cooldown_hours)} hours"
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """SELECT id, token_symbol, pnl_usd, pnl_pct, status, closed_at
                   FROM paper_trades
                   WHERE token_address = ? AND status != 'OPEN' AND (status = 'CLOSED_SL' OR pnl_usd < 0)
                     AND closed_at >= datetime('now', ?)
                   ORDER BY closed_at DESC LIMIT 1""",
                (token_address, time_filter)
            )
            row = await cursor.fetchone()
            if row:
                loss_usd = row["pnl_usd"] or 0
                loss_pct = row["pnl_pct"] or 0
                symbol = row["token_symbol"] or token_address[:8]
                reason = f"{symbol} hit SL ({loss_pct:.1f}%, ${loss_usd:.2f}) within last {int(cooldown_hours)}h"
                return True, reason
        return False, None

    async def get_trader_reputation(self, handle: str) -> dict:
        """Get trader win-rate and multiplier based on actual performance in our bot."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """SELECT t.id, t.total_signals, t.winning_signals, t.consecutive_losses,
                          COUNT(p.id) as trades_count,
                          SUM(CASE WHEN p.pnl_usd > 0 THEN 1 ELSE 0 END) as wins_count
                   FROM traders t
                   LEFT JOIN paper_trades p ON p.trader_id = t.id AND p.status != 'OPEN'
                   WHERE t.username = ? OR t.telegram_user_id = ?
                   GROUP BY t.id""",
                (handle, handle)
            )
            row = await cursor.fetchone()
            if not row or not row["trades_count"]:
                return {"trades": 0, "wins": 0, "win_rate": 50.0, "size_multiplier": 1.0}

            trades = row["trades_count"] or 0
            wins = row["wins_count"] or 0
            win_rate = (wins / trades * 100) if trades > 0 else 50.0

            # Dynamic multiplier:
            # > 70% WR -> 1.35x (scale up to ~$5.00)
            # 50 - 70% WR -> 1.0x (standard ~$3.50)
            # < 40% WR -> 0.5x (downscale to ~$1.50)
            if trades >= 2:
                if win_rate >= 70.0:
                    multiplier = 1.35
                elif win_rate >= 50.0:
                    multiplier = 1.0
                elif win_rate < 40.0:
                    multiplier = 0.45
                else:
                    multiplier = 0.8
            else:
                multiplier = 1.0

            return {
                "trades": trades,
                "wins": wins,
                "win_rate": win_rate,
                "consecutive_losses": row["consecutive_losses"] or 0,
                "size_multiplier": multiplier
            }

    async def record_partial_scale_out(self, trade_id: int, partial_pnl_usd: float,
                                        new_size_usd: float, new_sl: float, scale_stage: int = 1,
                                        usd_received: float = None, tokens_remaining_raw: int = None,
                                        fees_sol: float = 0.0, exit_tx: str = None) -> dict | None:
        """
        Book a tiered scale-out (TP1/TP2) atomically.

        Fixes vs the old version:
          * the portfolio UPDATE had NO `WHERE id`, so a duplicate portfolio row would
            be credited twice,
          * it incremented `total_pnl_usd` directly, which the next close then
            overwrote with a sum that excluded partial_pnl_usd — silently erasing every
            scale-out profit from reported PnL. Stats are now recomputed one way only.
          * the credit is derived from REALIZED proceeds when available, not from a
            price-model estimate.
          * guarded on stage so a retry cannot book the same tier twice.
        """
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await conn.execute(
                    """SELECT position_size_usd, token_symbol, is_scaled_out
                       FROM paper_trades
                       WHERE id = ? AND status = 'OPEN' AND COALESCE(is_scaled_out, 0) < ?""",
                    (trade_id, scale_stage),
                )
                row = await cur.fetchone()
                if not row:
                    await conn.execute("ROLLBACK")
                    logger.info("record_partial_scale_out: trade #%d already at/past stage %d — skipping",
                                trade_id, scale_stage)
                    return None

                prev_size = float(row["position_size_usd"] or 0.0)
                principal_released = max(0.0, prev_size - new_size_usd)
                credit = float(usd_received) if usd_received is not None else (
                    principal_released + float(partial_pnl_usd or 0.0)
                )

                # MAX() so a scale-out can never ratchet the stop DOWN, even if a caller
                # passes a lower value than the trailing stop already reached.
                await conn.execute(
                    """UPDATE paper_trades
                       SET position_size_usd = ?,
                           stop_loss_price = MAX(COALESCE(stop_loss_price, 0), ?),
                           is_scaled_out = ?,
                           partial_pnl_usd = COALESCE(partial_pnl_usd, 0) + ?,
                           usd_received = COALESCE(usd_received, 0) + ?,
                           fees_sol = COALESCE(fees_sol, 0) + ?,
                           tokens_held_raw = COALESCE(?, tokens_held_raw),
                           exit_tx_hash = COALESCE(?, exit_tx_hash),
                           last_scale_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (new_size_usd, new_sl, scale_stage, partial_pnl_usd or 0.0,
                     credit if usd_received is not None else 0.0, fees_sol or 0.0,
                     tokens_remaining_raw, exit_tx, trade_id),
                )

                await conn.execute(
                    """UPDATE portfolio SET current_balance = current_balance + ?,
                                            updated_at = CURRENT_TIMESTAMP
                       WHERE id = (SELECT MAX(id) FROM portfolio)""",
                    (credit,),
                )

                cur = await conn.execute(
                    "SELECT current_balance FROM portfolio ORDER BY id DESC LIMIT 1"
                )
                br = await cur.fetchone()
                balance_after = br["current_balance"] if br else None

                await conn.execute(
                    """INSERT INTO ledger (trade_id, event, delta_usd, balance_after, detail)
                       VALUES (?, ?, ?, ?, ?)""",
                    (trade_id, f"SCALE_OUT_TP{scale_stage}", credit, balance_after,
                     (f"{row['token_symbol']} released=${principal_released:.4f} "
                      f"profit=${float(partial_pnl_usd or 0):.4f} "
                      f"remaining=${new_size_usd:.4f} newSL={new_sl:.10f} tx={exit_tx or '-'}")),
                )

                await conn.execute("COMMIT")
                return {"credited_usd": credit, "balance_after": balance_after}
            except Exception:
                try:
                    await conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    # ──────────────────────────────────────────────
    #  Atomic money primitives + runtime state  (v3)
    # ──────────────────────────────────────────────

    async def debit_for_open(self, amount_usd: float, trade_id: int = None,
                             detail: str = "") -> dict:
        """
        Atomically reserve capital for a new position.

        The old code did get_portfolio() -> subtract in Python -> update_portfolio(),
        across two separate connections. Under the 5s/180s/websocket/Telegram writers
        that is a classic lost update: a concurrent close could erase the debit
        entirely. It also never checked that the balance could cover the position, so
        current_balance could go negative.

        Returns {"ok": bool, "balance_after": float, "error": str|None}.
        """
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await conn.execute(
                    "SELECT id, current_balance FROM portfolio ORDER BY id DESC LIMIT 1"
                )
                row = await cur.fetchone()
                if not row:
                    await conn.execute("ROLLBACK")
                    return {"ok": False, "balance_after": 0.0, "error": "Portfolio not initialized"}

                pid, balance = row["id"], float(row["current_balance"] or 0.0)
                if amount_usd <= 0:
                    await conn.execute("ROLLBACK")
                    return {"ok": False, "balance_after": balance, "error": "Non-positive position size"}
                if amount_usd > balance:
                    await conn.execute("ROLLBACK")
                    return {
                        "ok": False, "balance_after": balance,
                        "error": (f"Insufficient book balance: need ${amount_usd:.2f}, "
                                  f"have ${balance:.2f}"),
                    }

                await conn.execute(
                    """UPDATE portfolio SET current_balance = current_balance - ?,
                                            updated_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (amount_usd, pid),
                )
                new_balance = balance - amount_usd
                await conn.execute(
                    """INSERT INTO ledger (trade_id, event, delta_usd, balance_after, detail)
                       VALUES (?, 'OPEN', ?, ?, ?)""",
                    (trade_id, -amount_usd, new_balance, detail),
                )
                await conn.execute("COMMIT")
                return {"ok": True, "balance_after": new_balance, "error": None}
            except Exception:
                try:
                    await conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    async def credit_balance(self, amount_usd: float, event: str, trade_id: int = None,
                             detail: str = "") -> float | None:
        """Atomic credit (refunds, reconciliation adjustments, gas conversions)."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """UPDATE portfolio SET current_balance = current_balance + ?,
                                        updated_at = CURRENT_TIMESTAMP
                   WHERE id = (SELECT MAX(id) FROM portfolio)""",
                (amount_usd,),
            )
            cur = await conn.execute("SELECT current_balance FROM portfolio ORDER BY id DESC LIMIT 1")
            row = await cur.fetchone()
            bal = row["current_balance"] if row else None
            await conn.execute(
                """INSERT INTO ledger (trade_id, event, delta_usd, balance_after, detail)
                   VALUES (?, ?, ?, ?, ?)""",
                (trade_id, event, amount_usd, bal, detail),
            )
            await conn.commit()
            return bal

    async def set_portfolio_balance(self, balance: float, reason: str) -> None:
        """
        Hard-set the book balance. Used ONLY by reconciliation when the on-chain
        wallet is the authority. Always leaves a ledger trail.
        """
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cur = await conn.execute("SELECT id, current_balance FROM portfolio ORDER BY id DESC LIMIT 1")
            row = await cur.fetchone()
            if not row:
                return
            delta = balance - float(row["current_balance"] or 0.0)
            await conn.execute(
                "UPDATE portfolio SET current_balance = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (balance, row["id"]),
            )
            await conn.execute(
                """INSERT INTO ledger (event, delta_usd, balance_after, detail)
                   VALUES ('RECONCILE', ?, ?, ?)""",
                (delta, balance, reason),
            )
            await conn.commit()
            logger.warning("RECONCILE: book balance set to $%.4f (delta $%+.4f) — %s",
                           balance, delta, reason)

    async def record_fill(self, trade_id: int, entry_price: float, tokens_held: float,
                          tokens_held_raw: int, usd_spent: float, tx_hash: str = None,
                          fees_sol: float = 0.0) -> None:
        """Write back what the buy ACTUALLY filled at, replacing the modelled entry."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """UPDATE paper_trades
                   SET entry_price = ?, tokens_held = ?, tokens_held_raw = ?, usd_spent = ?,
                       tx_hash = COALESCE(?, tx_hash), fees_sol = COALESCE(fees_sol, 0) + ?,
                       highest_price = ?
                   WHERE id = ?""",
                (entry_price, tokens_held, tokens_held_raw, usd_spent, tx_hash,
                 fees_sol or 0.0, entry_price, trade_id),
            )
            await conn.commit()

    async def set_trade_handle(self, trade_id: int, handle: str,
                               whale_entry_usd: float = 0.0) -> None:
        """
        Record which whale this trade copied and how big THEIR position was.

        The whale's own size is what makes a later sell alert interpretable: selling
        $500 out of a $100k position is a trim, out of a $600 position it is an exit.
        """
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """UPDATE paper_trades
                   SET trader_handle = ?, whale_entry_usd = ?
                   WHERE id = ?""",
                (handle, float(whale_entry_usd or 0.0), trade_id),
            )
            await conn.commit()

    async def update_stop_loss(self, trade_id: int, new_sl: float,
                               highest_price: float = None) -> None:
        """
        Persist a trailing-stop ratchet.

        The old code only mutated the in-memory dict, so every restart reset the trail
        to the entry price — handing back all locked-in gains. `highest_price` is stored
        too so the ratchet itself survives a restart.
        """
        async with self._connect() as conn:
            await self._setup_conn(conn)
            if highest_price is None:
                await conn.execute(
                    "UPDATE paper_trades SET stop_loss_price = ? WHERE id = ? AND status = 'OPEN'",
                    (new_sl, trade_id),
                )
            else:
                await conn.execute(
                    """UPDATE paper_trades
                       SET stop_loss_price = ?, highest_price = MAX(COALESCE(highest_price, 0), ?)
                       WHERE id = ? AND status = 'OPEN'""",
                    (new_sl, highest_price, trade_id),
                )
            await conn.commit()

    async def update_highest_price(self, trade_id: int, price: float) -> None:
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """UPDATE paper_trades SET highest_price = MAX(COALESCE(highest_price, 0), ?)
                   WHERE id = ? AND status = 'OPEN'""",
                (price, trade_id),
            )
            await conn.commit()

    async def record_exit_failure(self, trade_id: int, error: str) -> int:
        """
        Count consecutive exit failures so a permanently unsellable token cannot pin a
        position slot forever while the 5s loop retries it in silence.
        Returns the new attempt count.
        """
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """UPDATE paper_trades
                   SET exit_attempts = COALESCE(exit_attempts, 0) + 1, last_exit_error = ?
                   WHERE id = ?""",
                (str(error)[:500], trade_id),
            )
            await conn.commit()
            cur = await conn.execute("SELECT exit_attempts FROM paper_trades WHERE id = ?", (trade_id,))
            row = await cur.fetchone()
            return int(row["exit_attempts"] or 0) if row else 0

    async def reset_exit_failures(self, trade_id: int) -> None:
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                "UPDATE paper_trades SET exit_attempts = 0, last_exit_error = NULL WHERE id = ?",
                (trade_id,),
            )
            await conn.commit()

    async def mark_needs_reconcile(self, trade_id: int, flag: bool = True,
                                   note: str = "") -> None:
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                "UPDATE paper_trades SET needs_reconcile = ?, last_exit_error = COALESCE(?, last_exit_error) WHERE id = ?",
                (1 if flag else 0, note[:500] or None, trade_id),
            )
            await conn.commit()

    # ---- Runtime state (survives restarts; the halt flag lives here) ----

    async def set_state(self, key: str, value: str) -> None:
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """INSERT INTO bot_state (key, value, updated_at)
                   VALUES (?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                                  updated_at = CURRENT_TIMESTAMP""",
                (key, str(value)),
            )
            await conn.commit()

    async def get_state(self, key: str, default: str = None) -> str | None:
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cur = await conn.execute("SELECT value FROM bot_state WHERE key = ?", (key,))
            row = await cur.fetchone()
            return row["value"] if row else default

    async def is_halted(self) -> bool:
        return (await self.get_state("halted", "0")) == "1"

    async def set_halted(self, halted: bool, reason: str = "") -> None:
        await self.set_state("halted", "1" if halted else "0")
        await self.set_state("halt_reason", reason)
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                "INSERT INTO ledger (event, delta_usd, detail) VALUES (?, 0, ?)",
                ("HALT" if halted else "RESUME", reason),
            )
            await conn.commit()

    # ---- Honest performance reporting ----

    async def get_realized_performance(self) -> dict:
        """
        The honest scoreboard: realized PnL including scale-out profits AND network
        fees, plus how much of it was actually executed on chain vs simulated.
        This is the number to judge the strategy by.
        """
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cur = await conn.execute(
                """SELECT
                     COUNT(*) AS closed,
                     COALESCE(SUM(COALESCE(pnl_usd,0) + COALESCE(partial_pnl_usd,0)), 0) AS gross_pnl,
                     COALESCE(SUM(COALESCE(fees_sol,0)), 0) AS fees_sol,
                     COALESCE(SUM(CASE WHEN (COALESCE(pnl_usd,0)+COALESCE(partial_pnl_usd,0)) > 0
                                       THEN 1 ELSE 0 END), 0) AS wins,
                     COALESCE(SUM(CASE WHEN is_live = 1 THEN 1 ELSE 0 END), 0) AS live_trades,
                     COALESCE(SUM(CASE WHEN is_live = 1
                                       THEN COALESCE(pnl_usd,0)+COALESCE(partial_pnl_usd,0)
                                       ELSE 0 END), 0) AS live_pnl,
                     COALESCE(SUM(CASE WHEN is_live = 1 THEN COALESCE(usd_spent,0) ELSE 0 END), 0) AS live_spent,
                     COALESCE(SUM(CASE WHEN is_live = 1 THEN COALESCE(usd_received,0) ELSE 0 END), 0) AS live_received
                   FROM paper_trades WHERE status != 'OPEN'"""
            )
            s = dict(await cur.fetchone())

            cur = await conn.execute(
                "SELECT COUNT(*) AS n FROM paper_trades WHERE status = 'OPEN'"
            )
            s["open_trades"] = int(dict(await cur.fetchone())["n"])

            cur = await conn.execute(
                "SELECT COUNT(*) AS n FROM paper_trades WHERE COALESCE(needs_reconcile,0) = 1"
            )
            s["needs_reconcile"] = int(dict(await cur.fetchone())["n"])

        closed = s["closed"] or 0
        s["win_rate"] = (s["wins"] / closed * 100) if closed else 0.0
        # The truest figure available: real dollars out vs real dollars back in.
        s["live_realized_usd"] = (s["live_received"] or 0.0) - (s["live_spent"] or 0.0)
        return s

    async def get_ledger(self, limit: int = 50) -> list[dict]:
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cur = await conn.execute(
                "SELECT * FROM ledger ORDER BY id DESC LIMIT ?", (limit,)
            )
            return [dict(r) for r in await cur.fetchall()]


    # ──────────────────────────────────────────────
    #  Trader scout — our own measured record of each trader
    # ──────────────────────────────────────────────

    async def record_trader_close(self, handle: str, realized_usd: float) -> None:
        """
        Record one observed position close. Called for EVERY sell alert in the feed, not
        only tokens we hold — that is what makes the record broad enough to be useful.
        """
        if not handle:
            return
        win = 1 if realized_usd > 0 else 0
        loss = 1 if realized_usd < 0 else 0
        async with self._connect() as conn:
            await self._setup_conn(conn)
            await conn.execute(
                """INSERT INTO trader_observations
                       (handle, closes, wins, losses, gross_win_usd, gross_loss_usd, realized_usd)
                   VALUES (?, 1, ?, ?, ?, ?, ?)
                   ON CONFLICT(handle) DO UPDATE SET
                       closes = closes + 1,
                       wins = wins + ?,
                       losses = losses + ?,
                       gross_win_usd = gross_win_usd + ?,
                       gross_loss_usd = gross_loss_usd + ?,
                       realized_usd = realized_usd + ?,
                       last_seen = CURRENT_TIMESTAMP""",
                (handle, win, loss,
                 max(0.0, realized_usd), abs(min(0.0, realized_usd)), realized_usd,
                 win, loss,
                 max(0.0, realized_usd), abs(min(0.0, realized_usd)), realized_usd),
            )
            await conn.commit()

    async def get_trader_observation(self, handle: str) -> dict | None:
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cur = await conn.execute(
                "SELECT * FROM trader_observations WHERE handle = ?", (handle,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_scouted_traders(self, min_closes: int = 4, limit: int = 50) -> list[dict]:
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cur = await conn.execute(
                """SELECT * FROM trader_observations
                   WHERE closes >= ?
                   ORDER BY realized_usd DESC LIMIT ?""",
                (min_closes, limit))
            return [dict(r) for r in await cur.fetchall()]

    # ──────────────────────────────────────────────
    #  Multi-Wallet Management (For Friend & VIP Clients)
    # ──────────────────────────────────────────────

    async def add_managed_wallet(self, owner_name: str, chain: str, address: str,
                                 private_key: str = "", allocated_capital: float = 50.0) -> int:
        """
        Add a wallet for tracking.

        SECURITY: the `private_key` argument is accepted for call-site compatibility but
        is deliberately NEVER persisted. The old code wrote the live 88-char base58
        secret into this table in cleartext on every startup, so any DB copy, backup,
        Render shell session or added /health field would have leaked the wallet.
        The signing key now lives only in the process environment.
        """
        if private_key:
            logger.warning(
                "add_managed_wallet: refusing to persist a private key for '%s' "
                "(keys belong in env only)", owner_name,
            )
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """INSERT INTO managed_wallets (owner_name, chain, address, private_key, allocated_capital, is_active)
                   VALUES (?, ?, ?, '', ?, 1)""",
                (owner_name, chain.lower(), address, allocated_capital)
            )
            await conn.commit()
            return cursor.lastrowid

    async def purge_stored_private_keys(self) -> int:
        """
        Scrub any private key previously written to the DB by older versions.
        Called on every startup so an existing deployment self-heals.
        """
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cur = await conn.execute(
                "UPDATE managed_wallets SET private_key = '' WHERE COALESCE(private_key, '') != ''"
            )
            await conn.commit()
            n = cur.rowcount or 0
            if n:
                logger.warning("SECURITY: scrubbed %d plaintext private key(s) from managed_wallets", n)
            return n

    async def update_wallet_capital(self, wallet_id: int, new_capital: float) -> bool:
        """Update allocated capital for a managed wallet."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                "UPDATE managed_wallets SET allocated_capital = ? WHERE id = ?",
                (new_capital, wallet_id)
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def get_managed_wallets(self) -> list[dict]:
        """Get all registered managed wallets."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute("SELECT * FROM managed_wallets ORDER BY id ASC")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def delete_managed_wallet(self, wallet_id: int) -> bool:
        """Remove a managed wallet."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute("DELETE FROM managed_wallets WHERE id = ?", (wallet_id,))
            await conn.commit()
            return cursor.rowcount > 0

    async def set_wallet_mode(self, wallet_id: int, mode: str) -> bool:
        """Switch a wallet between PAPER and LIVE trading mode."""
        mode_val = mode.upper()
        if mode_val not in ("PAPER", "LIVE"):
            return False
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                "UPDATE managed_wallets SET trading_mode = ? WHERE id = ?",
                (mode_val, wallet_id)
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def get_wallet_by_id(self, wallet_id: int) -> dict | None:
        """Get a managed wallet by ID."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute("SELECT * FROM managed_wallets WHERE id = ?", (wallet_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_wallet_by_name(self, query: str) -> dict | None:
        """Find a managed wallet by ID or case-insensitive owner name."""
        query_clean = str(query).strip()
        if not query_clean:
            return None

        async with self._connect() as conn:
            await self._setup_conn(conn)
            # Try by numeric ID
            if query_clean.isdigit():
                cursor = await conn.execute("SELECT * FROM managed_wallets WHERE id = ?", (int(query_clean),))
                row = await cursor.fetchone()
                if row:
                    return dict(row)

            # Exact match by owner name (case-insensitive)
            cursor = await conn.execute(
                "SELECT * FROM managed_wallets WHERE LOWER(owner_name) = LOWER(?)",
                (query_clean,)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

            # NOTE: the substring LIKE fallback that used to live here was removed.
            # Combined with an unauthenticated /addwallet it let anyone register a
            # one-character wallet name that would then capture the name resolution
            # used by /withdraw's argument parsing. Exact match or ID only.

    async def get_wallet_trades(self, wallet_id: int, limit: int = 50) -> list[dict]:
        """Get recent trades for a specific managed wallet."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """SELECT pt.*, t.username, t.display_name, t.trust_score as trader_trust_score
                   FROM paper_trades pt
                   LEFT JOIN traders t ON pt.trader_id = t.id
                   WHERE pt.wallet_id = ?
                   ORDER BY pt.opened_at DESC LIMIT ?""",
                (wallet_id, limit)
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_wallet_open_positions(self, wallet_id: int) -> list[dict]:
        """Get active open positions for a specific managed wallet."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                """SELECT pt.*, t.username, t.display_name, t.trust_score as trader_trust_score
                   FROM paper_trades pt
                   LEFT JOIN traders t ON pt.trader_id = t.id
                   WHERE pt.wallet_id = ? AND pt.status = 'OPEN'
                   ORDER BY pt.opened_at DESC""",
                (wallet_id,)
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_wallet_stats(self, wallet_id: int) -> dict:
        """Calculate performance statistics for a specific managed wallet."""
        async with self._connect() as conn:
            await self._setup_conn(conn)
            cursor = await conn.execute(
                "SELECT * FROM paper_trades WHERE wallet_id = ? ORDER BY closed_at DESC",
                (wallet_id,)
            )
            trades = [dict(r) for r in await cursor.fetchall()]

            closed = [t for t in trades if t["status"] != "OPEN"]
            open_pos = [t for t in trades if t["status"] == "OPEN"]
            wins = sum(1 for t in closed if (t.get("pnl_usd") or 0) > 0)
            losses = sum(1 for t in closed if (t.get("pnl_usd") or 0) < 0)
            total_closed = len(closed)
            win_rate = (wins / total_closed * 100) if total_closed > 0 else 0.0
            realized_pnl = sum((t.get("pnl_usd") or 0) + (t.get("partial_pnl_usd") or 0) for t in closed)

            best_trade = max(closed, key=lambda t: t.get("pnl_pct", 0), default=None)
            worst_trade = min(closed, key=lambda t: t.get("pnl_pct", 0), default=None)

            return {
                "total_trades": total_closed,
                "winning_trades": wins,
                "losing_trades": losses,
                "win_rate": win_rate,
                "realized_pnl_usd": realized_pnl,
                "open_positions": len(open_pos),
                "open_trades": open_pos,
                "closed_trades": closed,
                "best_trade": best_trade,
                "worst_trade": worst_trade,
            }
