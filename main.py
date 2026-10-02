"""
FOMO Copy Trading Bot — Main Entry Point
Runs the fully autonomous elite trader copy-trading system.
"""

import asyncio
import logging
import os
import sys
from datetime import datetime, timezone, timedelta

os.makedirs("data", exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("data/fomo_bot.log", mode="a", encoding="utf-8"),
    ]
)
logger = logging.getLogger("FOMO")

from config import settings
from database.db import Database
from core.market_data import MarketData
from core.token_checker import TokenChecker
from core.signal_parser import SignalParser
from core.trader_scorer import TraderScorer
from core.risk_manager import RiskManager
from core.paper_trader import PaperTrader
from core.copy_engine import CopyEngine
from core.signal_listener import SignalListener
from core.auto_trader import AutoTrader
from core.solana_trader import SolanaLiveTrader
from bot.telegram_bot import TelegramControlBot


BANNER = """
===========================================================
    FOMO COPY TRADING BOT
    Copy Elite Traders | Auto Trade | Stay Profitable
    
    Mode: PAPER TRADING (Autonomous)
===========================================================
"""


async def auto_trade_loop(auto_trader: AutoTrader, notify_fn):
    """Background: Every 3 minutes, scan for elite trader buys and copy them."""
    logger.info("Auto-trader started (scans every 3 minutes)")

    # Initial delay to let everything initialize
    await asyncio.sleep(10)

    while True:
        try:
            actions = await auto_trader.run_scan()

            for action in actions:
                logger.info("AUTO: %s %s at $%.10f (Size: $%.2f)",
                            action.get("action"), action.get("token_symbol"),
                            action.get("entry_price", 0), action.get("position_size", 0))

                # Send Telegram notification
                if notify_fn:
                    try:
                        await notify_fn(action)
                    except Exception as e:
                        logger.error("Notification error: %s", e)

            stats = auto_trader.get_stats()
            if actions:
                logger.info("Scan complete: %d trades | Tracking %d elite traders | %d tokens traded total",
                            len(actions), stats.get("elite_traders", 0), stats.get("tokens_traded", 0))

            await asyncio.sleep(180)  # 3 minutes between scans

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Auto-trade loop error: %s", e, exc_info=True)
            await asyncio.sleep(60)


from aiohttp import web

async def start_health_server(port: int, db: Database, market_data: MarketData, auto_trader: AutoTrader = None):
    """Lightweight HTTP server for cloud health checks (Render, Koyeb, etc.)."""
    async def handle_ping(request):
        try:
            portfolio = await db.get_portfolio()
            open_trades = await db.get_open_trades()

            positions_data = []
            for t in open_trades:
                entry = t.get("entry_price", 0)
                cur_price = entry
                pnl_pct = 0.0
                pnl_usd = 0.0
                try:
                    pinfo = await market_data.get_token_price(t["token_address"], t["chain"])
                    if pinfo and pinfo.get("price_usd", 0) > 0:
                        cur_price = pinfo["price_usd"]
                        pnl_pct = ((cur_price - entry) / entry * 100) if entry > 0 else 0.0
                        pnl_usd = t.get("position_size_usd", 0) * (pnl_pct / 100)
                except Exception:
                    pass

                positions_data.append({
                    "symbol": t.get("token_symbol"),
                    "chain": t.get("chain"),
                    "entry_price": entry,
                    "current_price": cur_price,
                    "pnl_pct": round(pnl_pct, 2),
                    "pnl_usd": round(pnl_usd, 2),
                    "is_winning": pnl_pct > 0,
                    "size_usd": t.get("position_size_usd"),
                    "stop_loss": t.get("stop_loss_price"),
                    "tp1_target": entry * (1 + settings.TIERED_TP1_PCT / 100),
                    "tp2_target": entry * (1 + settings.TIERED_TP2_PCT / 100),
                    "tp3_target": max(t.get("take_profit_price", 0), entry * (1 + settings.TIERED_TP3_PCT / 100)),
                    "stage": t.get("is_scaled_out", 0) or 0,
                    "trader": t.get("display_name") or t.get("username") or "Elite Trader"
                })

            wallets = await db.get_managed_wallets()
            resp = {
                "status": "online",
                "app": "FOMO Copy Trading Bot",
                "version": "2.5-multi-account",
                "mode": settings.TRADING_MODE,
                "accounts": [w["owner_name"] for w in wallets],
                "balance": round(portfolio["current_balance"], 2) if portfolio else 100.0,
                "realized_pnl": round(portfolio["total_pnl_usd"], 2) if portfolio else 0.0,
                "trades": portfolio["total_trades"] if portfolio else 0,
                "wins": portfolio["winning_trades"] if portfolio else 0,
                "open_trades_count": len(open_trades),
                "open_positions": positions_data
            }
            if auto_trader:
                resp["auto_trader"] = {
                    "scans_completed": auto_trader._scan_count,
                    "elite_traders_tracked": len(auto_trader._elite_traders),
                    "tokens_evaluated": len(auto_trader._traded_tokens)
                }
            return web.json_response(resp)
        except Exception as e:
            return web.json_response({"status": "online", "error": str(e)})

    server = web.Application()
    server.router.add_get("/", handle_ping)
    server.router.add_get("/health", handle_ping)
    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Health check server online at http://0.0.0.0:%d", port)


async def price_update_loop(trader_scorer: TraderScorer, market_data: MarketData):
    """Background: Every 5 minutes, update signal prices and recalculate trader scores."""
    logger.info("Price update loop started (every 5 minutes)")
    while True:
        try:
            await asyncio.sleep(300)
            updated = await trader_scorer.update_all_signal_prices(market_data)
            if updated > 0:
                logger.info("Updated prices for %d signals", updated)
            await trader_scorer.update_all_trader_scores()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Price update error: %s", e)
            await asyncio.sleep(60)


async def position_check_loop(paper_trader: PaperTrader, bot: TelegramControlBot):
    """Background: Ultra-fast pulse checker every 5 seconds for SL/TP/trailing stops."""
    logger.info("Ultra-fast position checker started (every 5 seconds)")
    while True:
        try:
            await asyncio.sleep(5)
            closed = await paper_trader.check_and_close_positions()
            for trade in closed:
                if not trade or not isinstance(trade, dict):
                    continue
                pnl_sign = "+" if trade.get("pnl_usd", 0) >= 0 else ""
                logger.info(
                    "CLOSED: %s | PnL: %s$%.2f (%s%.1f%%) | %s",
                    trade.get("token_symbol", "?"), pnl_sign, trade.get("pnl_usd", 0),
                    pnl_sign, trade.get("pnl_pct", 0), trade.get("status", "")
                )
                await bot.send_trade_close_notification(trade)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Position check error: %s", e)
            await asyncio.sleep(30)


async def daily_recap_loop(bot: TelegramControlBot):
    """Background: Automatically post daily performance recap at 00:00 UTC every day."""
    logger.info("Daily recap scheduler started (posts every day at 00:00 UTC)")
    while True:
        try:
            now = datetime.now(timezone.utc)
            tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            wait_seconds = (tomorrow - now).total_seconds()

            logger.info("Next daily performance recap scheduled in %.1f hours (%d seconds)",
                        wait_seconds / 3600, int(wait_seconds))

            await asyncio.sleep(wait_seconds)

            logger.info("Broadcasting automated Daily Performance Recap...")
            await bot.send_daily_recap(hours=24.0)

            # Prevent double trigger in the same minute
            await asyncio.sleep(60)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Daily recap loop error: %s", e)
            await asyncio.sleep(300)


async def main():
    print(BANNER)
    logger.info("Starting FOMO Copy Trading Bot...")

    if not settings.TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN not set! Set it in .env")
        return

    # Initialize database
    logger.info("Initializing database...")
    db = Database()
    await db.init_db()
    await db.init_portfolio(settings.PAPER_TRADING_BALANCE)
    logger.info("Database ready")

    # Initialize all components
    market_data = MarketData()
    token_checker = TokenChecker(market_data)
    signal_parser = SignalParser()
    trader_scorer = TraderScorer(db)
    risk_manager = RiskManager(db)
    solana_trader = SolanaLiveTrader()
    paper_trader = PaperTrader(db, market_data, solana_trader=solana_trader)

    copy_engine = CopyEngine(
        db=db, market_data=market_data, token_checker=token_checker,
        signal_parser=signal_parser, trader_scorer=trader_scorer,
        risk_manager=risk_manager, paper_trader=paper_trader
    )

    # Auto Trader — the core autonomous engine
    auto_trader = AutoTrader(
        db=db, market_data=market_data, token_checker=token_checker,
        risk_manager=risk_manager, paper_trader=paper_trader
    )

    # Telegram Bot for dashboard + notifications
    bot = TelegramControlBot(db, paper_trader, trader_scorer)
    bot.market_data = market_data
    bot.token_checker = token_checker
    bot.signal_parser = signal_parser
    bot.risk_manager = risk_manager
    bot.copy_engine = copy_engine
    bot.auto_trader = auto_trader  # Give bot access to auto-trader stats
    bot.solana_trader = solana_trader
    event_callback = bot.set_event_callback()

    # Signal Listener (for channels where bot is admin)
    listener = SignalListener(copy_engine, on_event_callback=event_callback)

    # Live Trading & Wallet Balance Check
    live_active = settings.TRADING_MODE == "LIVE"
    live_sol_balance = 0.0
    live_usdc_balance = 0.0
    if settings.SOLANA_WALLET_ADDRESS:
        try:
            live_sol_balance = await solana_trader.get_sol_balance(settings.SOLANA_WALLET_ADDRESS)
            live_usdc_balance = await solana_trader.get_usdc_balance(settings.SOLANA_WALLET_ADDRESS)
            total_usd_val = round(live_usdc_balance + (live_sol_balance * 117.0), 2)

            # Register in managed_wallets if not already present
            existing_wallets = await db.get_managed_wallets()
            matched = [w for w in existing_wallets if w["address"] == settings.SOLANA_WALLET_ADDRESS]
            if not matched:
                wid = await db.add_managed_wallet(
                    owner_name="Kevin",
                    chain="solana",
                    address=settings.SOLANA_WALLET_ADDRESS,
                    private_key=settings.SOLANA_PRIVATE_KEY,
                    allocated_capital=total_usd_val if total_usd_val > 0 else 100.0
                )
                if live_active:
                    await db.set_wallet_mode(wid, "LIVE")
            else:
                if matched[0].get("owner_name") in ("Live Account", "Friend Live Account"):
                    async with db._connect() as conn:
                        await conn.execute("UPDATE managed_wallets SET owner_name = 'Kevin' WHERE id = ?", (matched[0]["id"],))
                        await conn.commit()
                if total_usd_val > matched[0].get("allocated_capital", 0):
                    await db.update_wallet_capital(matched[0]["id"], total_usd_val)
                if live_active and matched[0].get("trading_mode") != "LIVE":
                    await db.set_wallet_mode(matched[0]["id"], "LIVE")
        except Exception as e:
            logger.warning("Could not check live wallet balance: %s", e)

    portfolio = await db.get_portfolio()
    logger.info("-------------------------------------------")
    logger.info("  FOMO Copy Trading Bot - READY")
    logger.info("  Execution Mode: %s", "⚡ LIVE TRADING (Real On-Chain Swaps)" if live_active else "📝 PAPER TRADING")
    if live_active:
        logger.info("  Live Wallet: %s", settings.SOLANA_WALLET_ADDRESS)
        logger.info("  Live On-Chain Balance: %.4f SOL (~$%.2f USD) | USDC: $%.2f",
                    live_sol_balance, live_sol_balance * 117.0, live_usdc_balance)
    logger.info("  Portfolio Balance: $%.2f", portfolio["current_balance"] if portfolio else settings.PAPER_TRADING_BALANCE)
    logger.info("  Max Risk/Trade: %s%%", settings.MAX_RISK_PER_TRADE_PCT)
    logger.info("  Max Positions: %d", settings.MAX_OPEN_POSITIONS)
    logger.info("  Trailing Stop: Activates at +%s%%", settings.TRAILING_STOP_ACTIVATION_PCT)
    logger.info("  Daily Loss Limit: %s%%", settings.MAX_DAILY_LOSS_PCT)
    logger.info("-------------------------------------------")

    # Build Telegram bot
    from telegram.ext import Application, CommandHandler
    app = Application.builder().token(settings.TELEGRAM_BOT_TOKEN).build()

    commands = [
        ("start", bot._cmd_start),
        ("help", bot._cmd_help),
        ("status", bot._cmd_status),
        ("portfolio", bot._cmd_portfolio),
        ("traders", bot._cmd_traders),
        ("trades", bot._cmd_trades),
        ("pnl", bot._cmd_pnl),
        ("positions", bot._cmd_positions),
        ("close", bot._cmd_close),
        ("leaderboard", bot._cmd_leaderboard),
        ("test", bot._cmd_test),
        ("check", bot._cmd_check),
        ("price", bot._cmd_price),
        ("wallets", bot._cmd_wallets),
        ("addwallet", bot._cmd_addwallet),
        ("setmode", bot._cmd_setmode),
        ("withdraw", bot._cmd_withdraw),
        ("recap", bot._cmd_recap),
        ("daily", bot._cmd_recap),
    ]
    for cmd_name, handler in commands:
        app.add_handler(CommandHandler(cmd_name, handler))

    # Signal listener for manual channel monitoring
    app.add_handler(listener.get_handler())
    bot.app = app

    # Give auto_trader and paper_trader the notification callback for real-time and scale-out alerts
    auto_trader._notify_fn = event_callback
    paper_trader.on_event_callback = event_callback

    # Start background tasks
    tasks = [
        asyncio.create_task(auto_trade_loop(auto_trader, event_callback), name="auto_trader"),
        asyncio.create_task(auto_trader.start_realtime_feed(), name="fomo_ws_feed"),
        asyncio.create_task(price_update_loop(trader_scorer, market_data), name="price_updater"),
        asyncio.create_task(position_check_loop(paper_trader, bot), name="position_checker"),
        asyncio.create_task(daily_recap_loop(bot), name="daily_recap"),
    ]

    port = int(os.getenv("PORT", "0"))
    if port > 0:
        tasks.append(asyncio.create_task(start_health_server(port, db, market_data, auto_trader), name="health_server"))

    logger.info("Starting Telegram bot + Auto Trader...")
    logger.info("The bot will now AUTOMATICALLY find and copy elite traders!")
    logger.info("Send /start to your bot on Telegram to see the dashboard.")

    try:
        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        logger.info("Bot is LIVE! Auto-trading started.")
        await asyncio.Event().wait()

    except KeyboardInterrupt:
        logger.info("Shutting down...")
    except Exception as e:
        logger.error("Fatal error: %s", e, exc_info=True)
    finally:
        for task in tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:
            pass

        await auto_trader.close()
        await market_data.close()
        await token_checker.close()
        await solana_trader.close()
        logger.info("FOMO Copy Trading Bot stopped.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nGoodbye!")
