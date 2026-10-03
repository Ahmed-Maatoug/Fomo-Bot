"""
FOMO Copy Trading Bot — Main Entry Point

Changes from the previous orchestrator, and why:

  * AUTHORIZATION. 18 of 19 commands had no access control. `/test` executed a real
    ~$2.73 buy (ignoring its own honeypot check), `/close` force-sold positions, and
    `/setmode` / `/addwallet` wrote money config — all open to anyone who found the
    bot's @username. Every handler is now wrapped in an admin guard at registration, so
    there is exactly one place to get this right.

  * RECONCILIATION LOOP. Nothing ever compared the book to the chain. A swap that failed
    on chain left a phantom position whose fabricated PnL was credited to the real book —
    the mechanism that inflated the balance ~26x and produced a 100%-of-capital trade.

  * GAS KEEPER. The wallet had stranded itself with 0.00197 SOL, less than the rent for a
    single token account, so every new-token buy failed silently. A keeper now reclaims
    dead account rent and converts a little USDC to SOL when needed.

  * BALANCE SEEDING. On a fresh DB (which Render's ephemeral disk forces on every deploy)
    init_portfolio seeded $100 regardless of what the wallet really held, and position
    sizing is a percentage of that number. In LIVE mode the book is now seeded from the
    real on-chain USDC balance.

  * STARTUP VALIDATION. A misconfigured LIVE deployment now refuses to trade instead of
    discovering the problem with real money.

  * The banner no longer always says "Mode: PAPER TRADING" while trading real money.
"""

import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from functools import wraps

os.makedirs("data", exist_ok=True)

from config import settings  # noqa: E402  (must load .env before anything reads it)

logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("data/fomo_bot.log", mode="a", encoding="utf-8"),
    ],
)

# httpx logs the full getUpdates URL at INFO, which writes the Telegram BOT TOKEN into
# data/fomo_bot.log in plaintext. That is how the token in this repo's log leaked.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram.ext.Updater").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

logger = logging.getLogger("FOMO")

from aiohttp import web  # noqa: E402

from bot.telegram_bot import TelegramControlBot  # noqa: E402
from core.auto_trader import AutoTrader  # noqa: E402
from core.copy_engine import CopyEngine  # noqa: E402
from core.market_data import MarketData  # noqa: E402
from core.paper_trader import TradeEngine  # noqa: E402
from core.risk_manager import RiskManager  # noqa: E402
from core.signal_listener import SignalListener  # noqa: E402
from core.signal_parser import SignalParser  # noqa: E402
from core.solana_trader import SolanaLiveTrader  # noqa: E402
from core.token_checker import TokenChecker  # noqa: E402
from core.trader_scorer import TraderScorer  # noqa: E402
from database.db import Database  # noqa: E402


def banner(live: bool) -> str:
    mode = "LIVE TRADING — REAL ON-CHAIN SWAPS" if live else "PAPER TRADING — SIMULATED"
    return f"""
===========================================================
    FOMO COPY TRADING BOT  v3.0
    Copy Elite Traders | Verified Settlement | Hard Risk Caps

    Mode: {mode}
===========================================================
"""


# ──────────────────────────────────────────────
#  Authorization
# ──────────────────────────────────────────────

def admin_only(handler):
    """
    Reject commands from anyone but the configured admin.

    Wrapping at registration means a newly added command is protected by default —
    the previous per-handler approach left 18 of 19 commands wide open.
    """
    @wraps(handler)
    async def guarded(update, context):
        user = update.effective_user
        chat = update.effective_chat
        uid = user.id if user else None

        allowed = {settings.TELEGRAM_ADMIN_CHAT_ID, *settings.EXTRA_ADMIN_IDS} - {0, None}
        if uid not in allowed:
            logger.warning(
                "DENIED %s from user_id=%s (@%s) chat=%s",
                getattr(update.message, "text", "?"), uid,
                getattr(user, "username", "?"), getattr(chat, "id", "?"),
            )
            try:
                await update.message.reply_text(
                    "⛔ This bot is private and controls a live trading wallet.\n"
                    "Your user ID is not authorized."
                )
            except Exception:
                pass
            return
        return await handler(update, context)

    return guarded


# ──────────────────────────────────────────────
#  Background loops
# ──────────────────────────────────────────────

async def auto_trade_loop(auto_trader: AutoTrader, notify_fn, db: Database):
    interval = settings.SCAN_INTERVAL_SECONDS
    logger.info("Auto-trader started (scan every %.0fs)", interval)
    await asyncio.sleep(15)

    while True:
        try:
            actions = await auto_trader.run_scan()
            for action in actions:
                logger.info(
                    "AUTO: %s %s @ $%.10f (size $%.2f)",
                    action.get("action"), action.get("token_symbol"),
                    action.get("entry_price", 0), action.get("position_size", 0),
                )
                if notify_fn:
                    try:
                        await notify_fn(action)
                    except Exception as e:
                        logger.error("Notification error: %s", e)
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Auto-trade loop error: %s", e, exc_info=True)
            await asyncio.sleep(60)


async def position_check_loop(engine: TradeEngine, bot: TelegramControlBot):
    """
    SL/TP/trailing monitor. Runs even while trading is halted — a halt must stop new
    entries, never stop protecting money already at risk.
    """
    interval = settings.POSITION_CHECK_INTERVAL_SECONDS
    logger.info("Position monitor started (every %.0fs)", interval)
    consecutive_errors = 0

    while True:
        try:
            await asyncio.sleep(interval)
            closed = await engine.check_and_close_positions()
            consecutive_errors = 0

            for trade in closed:
                if not isinstance(trade, dict):
                    continue
                total = trade.get("total_pnl_usd", trade.get("pnl_usd", 0))
                logger.info(
                    "CLOSED: %s | PnL $%+.4f (%+.2f%%) | %s",
                    trade.get("token_symbol", "?"), total,
                    trade.get("pnl_pct", 0), trade.get("status", ""),
                )
                try:
                    await bot.send_trade_close_notification(trade)
                except Exception as e:
                    logger.error("Close notification failed: %s", e)
        except asyncio.CancelledError:
            break
        except Exception as e:
            consecutive_errors += 1
            logger.error("Position check error (%d in a row): %s", consecutive_errors, e,
                         exc_info=consecutive_errors <= 2)
            # Back off a little, but never for long: this loop is the only thing
            # enforcing stop losses. The old code slept 30s on any error.
            await asyncio.sleep(min(15, 2 * consecutive_errors))


async def reconcile_loop(engine: TradeEngine, bot: TelegramControlBot):
    """Periodically force the book to agree with the chain."""
    if settings.TRADING_MODE != "LIVE":
        logger.info("Reconcile loop idle (PAPER mode)")
        return

    interval = settings.RECONCILE_INTERVAL_SECONDS
    logger.info("Reconcile loop started (every %.0fs)", interval)
    await asyncio.sleep(60)
    last_alert = None

    while True:
        try:
            rep = await engine.reconcile(fix_balance=True)

            # Only ACTIONABLE findings are worth waking the operator. Dust that cannot
            # be adopted is a permanent, unchanging condition; alerting on it every
            # cycle would train them to ignore the channel, and a real reconcile alert
            # is something they must not miss.
            actionable = (rep["phantom_closed"] or rep.get("adopted")
                          or rep.get("balance_adjusted"))

            if rep.get("dust"):
                logger.info("Reconcile: %d dust holding(s) ignored — %s",
                            rep["dust"], "; ".join(rep.get("dust_notes", [])[:3]))

            if actionable:
                logger.warning(
                    "RECONCILE: %d phantom closed, %d adopted, balance %s",
                    rep["phantom_closed"], rep.get("adopted", 0),
                    rep.get("balance_adjusted") or "unchanged",
                )
                detail = "\n".join(f"• {n}" for n in rep["notes"][:8]) or "see logs"
                # Don't repeat an identical alert cycle after cycle.
                if detail != last_alert:
                    last_alert = detail
                    try:
                        await bot.notify_admin(
                            "🔄 <b>Reconciliation adjusted the book</b>\n\n" + detail
                        )
                    except Exception:
                        pass
            else:
                last_alert = None
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Reconcile loop error: %s", e)
            await asyncio.sleep(300)


async def gas_keeper_loop(solana: SolanaLiveTrader, bot: TelegramControlBot, db: Database):
    """
    Keep enough native SOL to actually transact.

    This is the loop that fixes "the bot cannot buy anything": with 0.00197 SOL the
    wallet could not pay the ~0.00149 SOL rent for a new token account, so every buy
    into a fresh mint failed on chain while being reported as a success.
    """
    if settings.TRADING_MODE != "LIVE" or not settings.SOLANA_PRIVATE_KEY:
        return

    logger.info("Gas keeper started (floor %.4f SOL, target %.4f SOL)",
                settings.GAS_FLOOR_SOL, settings.GAS_TARGET_SOL)
    await asyncio.sleep(30)
    warned = False

    while True:
        try:
            sol = await solana.get_sol_balance(settings.SOLANA_WALLET_ADDRESS)
            if sol is None:
                await asyncio.sleep(300)
                continue

            # Recycle locked rent as soon as it is worth a transaction. Each empty token
            # account holds ~0.00149 SOL of refundable deposit; closing a batch of 8 costs
            # one ~0.00003 SOL fee and returns ~0.0119 SOL. Doing this only when gas runs
            # dry would leave that capital idle in the meantime.
            if settings.AUTO_RECLAIM_RENT:
                try:
                    empties = await solana.list_empty_token_accounts(settings.SOLANA_WALLET_ADDRESS)
                    if len(empties) >= settings.RECLAIM_WHEN_EMPTY_ACCOUNTS:
                        res = await solana.close_empty_token_accounts(settings.SOLANA_PRIVATE_KEY)
                        if res.get("closed"):
                            logger.info("Rent recycled: closed %d empty accounts, recovered %.6f SOL",
                                        res["closed"], res["reclaimed_sol"])
                            sol = res.get("sol_balance") or sol
                except Exception as e:
                    logger.debug("Proactive rent reclaim skipped: %s", e)

            if sol < settings.GAS_FLOOR_SOL:
                logger.warning("Gas low: %.6f SOL < floor %.4f", sol, settings.GAS_FLOOR_SOL)

                # (the proactive block above already attempted a reclaim this pass and
                #  the trader throttles repeats, so go straight to converting USDC)

                # Still short? Convert a little USDC.
                if sol < settings.GAS_FLOOR_SOL:
                    res = await solana.ensure_gas(
                        settings.SOLANA_PRIVATE_KEY,
                        target_sol=settings.GAS_TARGET_SOL,
                        floor_sol=settings.GAS_FLOOR_SOL,
                        max_usdc=settings.GAS_TOPUP_MAX_USDC,
                    )
                    if res.get("success") and not res.get("skipped"):
                        warned = False
                        await bot.notify_admin(
                            f"⛽ Topped up gas automatically.\nSOL balance now "
                            f"<b>{res.get('sol_balance') or 0:.6f}</b>"
                        )
                    elif not res.get("skipped") and not warned:
                        warned = True
                        await bot.notify_admin(
                            "⚠️ <b>Cannot buy new tokens — out of gas</b>\n\n"
                            f"{res.get('error')}\n\n"
                            f"Send a little SOL to <code>{settings.SOLANA_WALLET_ADDRESS}</code>"
                        )
            else:
                warned = False

            await asyncio.sleep(300)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Gas keeper error: %s", e)
            await asyncio.sleep(300)


async def keepalive_loop(bot: TelegramControlBot):
    """
    Keep a Render free web service from sleeping.

    A free Web Service spins down after ~15 minutes with no inbound HTTP. While it is
    down the FOMO websocket is disconnected and position_check_loop is not running, so
    open positions have NO stop loss. Pinging our own public URL counts as inbound
    traffic and keeps the instance warm.

    This PREVENTS sleep but cannot WAKE an instance that already slept, so an external
    uptime pinger remains the more reliable backstop.
    """
    url = (settings.KEEPALIVE_URL or "").strip().rstrip("/")
    if not url or settings.KEEPALIVE_INTERVAL_SECONDS <= 0:
        return
    target = f"{url}/health"
    interval = settings.KEEPALIVE_INTERVAL_SECONDS
    logger.info("Keepalive started: pinging %s every %.0fs to prevent spin-down",
                target, interval)

    import aiohttp as _aiohttp

    # Render serves Brotli, which aiohttp cannot decode without the optional `brotli`
    # package — advertising only gzip/deflate avoids a guaranteed failure on every ping.
    # We also never read the body: the request reaching the router is what keeps the
    # instance warm, and decoding it buys nothing.
    headers = {"Accept-Encoding": "gzip, deflate", "User-Agent": "FOMO-Bot-Keepalive/1.0"}
    consecutive_failures = 0
    sess = None
    await asyncio.sleep(60)

    while True:
        try:
            if sess is None or sess.closed:
                # ThreadedResolver for the same reason every other session in this
                # codebase uses it: the default resolver intermittently times out here.
                sess = _aiohttp.ClientSession(
                    connector=_aiohttp.TCPConnector(
                        resolver=_aiohttp.ThreadedResolver(), ssl=True),
                    headers=headers,
                )
            async with sess.get(target, timeout=_aiohttp.ClientTimeout(total=30)) as r:
                if r.status == 200:
                    consecutive_failures = 0
                    logger.debug("keepalive ok")
                else:
                    consecutive_failures += 1
                    logger.warning("Keepalive got HTTP %d from %s", r.status, target)
        except asyncio.CancelledError:
            break
        except Exception as e:
            consecutive_failures += 1
            logger.warning("Keepalive ping failed (%d in a row): %s", consecutive_failures, e)
            if sess and not sess.closed:
                await sess.close()
            sess = None
            if consecutive_failures == 3:
                try:
                    await bot.notify_admin(
                        "\u26a0\ufe0f <b>Keepalive is failing</b>\n\n"
                        f"Could not reach <code>{target}</code> three times running.\n"
                        "If this host sleeps, open positions stop being stop-lossed. "
                        "Consider an external uptime pinger."
                    )
                except Exception:
                    pass
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            break

    if sess and not sess.closed:
        await sess.close()


async def price_update_loop(trader_scorer: TraderScorer, market_data: MarketData):
    logger.info("Signal price tracker started (every 5 min)")
    while True:
        try:
            await asyncio.sleep(300)
            updated = await trader_scorer.update_all_signal_prices(market_data)
            if updated:
                logger.info("Updated prices for %d tracked signals", updated)
            await trader_scorer.update_all_trader_scores()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Price update error: %s", e)
            await asyncio.sleep(120)


async def daily_recap_loop(bot: TelegramControlBot):
    logger.info("Daily recap scheduler started (00:00 UTC)")
    while True:
        try:
            now = datetime.now(timezone.utc)
            tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            wait = (tomorrow - now).total_seconds()
            logger.info("Next recap in %.1f hours", wait / 3600)
            await asyncio.sleep(wait)
            await bot.send_daily_recap(hours=24.0)
            await asyncio.sleep(90)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Daily recap error: %s", e)
            await asyncio.sleep(300)


# ──────────────────────────────────────────────
#  Health server
# ──────────────────────────────────────────────

async def start_health_server(port: int, db: Database, market_data: MarketData,
                               auto_trader: AutoTrader, risk_manager: RiskManager):
    async def handle_ping(request):
        """
        Health endpoint.

        The old version returned {"status": "online"} even from inside its own exception
        handler, so Render's health check passed while the bot was broken. It now reports
        degraded/unhealthy honestly, and never exposes wallet material.
        """
        try:
            portfolio = await db.get_portfolio()
            open_trades = await db.get_open_trades()
            perf = await db.get_realized_performance()
            halted = await db.is_halted()

            positions = []
            for t in open_trades:
                entry = float(t.get("entry_price") or 0)
                cur, pnl_pct, pnl_usd = entry, 0.0, 0.0
                try:
                    p = await market_data.get_token_price(t["token_address"], t["chain"])
                    if p and p.get("price_usd", 0) > 0 and entry > 0:
                        cur = p["price_usd"]
                        pnl_pct = (cur - entry) / entry * 100
                        pnl_usd = float(t.get("position_size_usd") or 0) * pnl_pct / 100
                except Exception:
                    pass
                positions.append({
                    "symbol": t.get("token_symbol"),
                    "chain": t.get("chain"),
                    "is_live": bool(t.get("is_live")),
                    "entry_price": entry,
                    "current_price": cur,
                    "pnl_pct": round(pnl_pct, 2),
                    "pnl_usd": round(pnl_usd, 2),
                    "size_usd": t.get("position_size_usd"),
                    "stop_loss": t.get("stop_loss_price"),
                    "stage": t.get("is_scaled_out") or 0,
                    "needs_reconcile": bool(t.get("needs_reconcile")),
                })

            status = "online"
            if halted:
                status = "halted"
            elif perf["needs_reconcile"]:
                status = "degraded"

            return web.json_response({
                "status": status,
                "app": "FOMO Copy Trading Bot",
                "version": "3.0",
                "mode": settings.TRADING_MODE,
                "halted": halted,
                "halt_reason": await db.get_state("halt_reason", ""),
                "balance": round(float(portfolio["current_balance"]), 2) if portfolio else None,
                "initial_balance": round(float(portfolio["initial_balance"]), 2) if portfolio else None,
                "recorded_pnl": round(float(portfolio["total_pnl_usd"]), 2) if portfolio else None,
                "chain_measured_pnl": round(perf["live_realized_usd"], 4),
                "closed_trades": perf["closed"],
                "live_trades": perf["live_trades"],
                "win_rate": round(perf["win_rate"], 1),
                "open_trades_count": len(open_trades),
                "needs_reconcile": perf["needs_reconcile"],
                "open_positions": positions,
                "auto_trader": auto_trader.get_stats() if auto_trader else None,
            })
        except Exception as e:
            logger.error("Health endpoint error: %s", e)
            # Report the failure instead of claiming to be online.
            return web.json_response(
                {"status": "unhealthy", "error": str(e)}, status=503
            )

    server = web.Application()
    server.router.add_get("/", handle_ping)
    server.router.add_get("/health", handle_ping)
    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Health server listening on 0.0.0.0:%d", port)
    return runner


# ──────────────────────────────────────────────
#  Startup
# ──────────────────────────────────────────────

async def main():
    live = settings.TRADING_MODE == "LIVE"
    print(banner(live))

    problems = settings.validate()
    fatal = [p for p in problems if not p.startswith("(warning)")]
    for p in problems:
        (logger.error if not p.startswith("(warning)") else logger.warning)("CONFIG: %s", p)
    if fatal:
        logger.error("Refusing to start with %d fatal configuration problem(s).", len(fatal))
        return

    logger.info("Initializing database at %s ...", settings.DATABASE_PATH)
    db = Database()
    await db.init_db()
    await db.purge_stored_private_keys()

    market_data = MarketData()
    token_checker = TokenChecker(market_data)
    signal_parser = SignalParser()
    trader_scorer = TraderScorer(db)
    risk_manager = RiskManager(db)
    solana_trader = SolanaLiveTrader()
    engine = TradeEngine(db, market_data, solana_trader=solana_trader)

    # ---- Seed the book ----
    # On Render's ephemeral disk the DB is recreated on every deploy. Seeding $100 from
    # settings while the wallet holds something else makes every position size wrong,
    # because sizing is a percentage of this number.
    seed = settings.PAPER_TRADING_BALANCE
    on_chain_usdc = None
    on_chain_sol = None
    if live and settings.SOLANA_WALLET_ADDRESS:
        try:
            on_chain_sol = await solana_trader.get_sol_balance(settings.SOLANA_WALLET_ADDRESS)
            on_chain_usdc = await solana_trader.get_usdc_balance(settings.SOLANA_WALLET_ADDRESS)
            if on_chain_usdc is None:
                logger.warning(
                    "Could not read on-chain USDC at startup (RPC failure). Falling back to "
                    "PAPER_TRADING_BALANCE for seeding; reconciliation will correct it once "
                    "the RPC recovers."
                )
            if settings.SEED_BALANCE_FROM_CHAIN and on_chain_usdc and on_chain_usdc > 0:
                seed = round(on_chain_usdc, 2)
                logger.info("Seeding book from on-chain USDC: $%.2f", seed)
        except Exception as e:
            logger.warning("Could not read on-chain balances: %s", e)

    existed = await db.get_portfolio()
    await db.init_portfolio(seed)

    # An existing book that has drifted from the wallet gets corrected before we trade.
    if live and existed and settings.SEED_BALANCE_FROM_CHAIN and on_chain_usdc:
        book = float(existed["current_balance"])
        open_alloc = sum(float(t["position_size_usd"] or 0) for t in await db.get_open_trades())
        expected = on_chain_usdc
        if abs(book - expected) > max(1.0, expected * 0.05) and open_alloc == 0:
            logger.warning(
                "Book balance $%.2f disagrees with on-chain USDC $%.2f and no positions are "
                "open — correcting.", book, expected,
            )
            await db.set_portfolio_balance(expected, "startup: no open positions, chain is authority")

    if live and settings.SOLANA_WALLET_ADDRESS:
        try:
            wallets = await db.get_managed_wallets()
            if not any(w["address"] == settings.SOLANA_WALLET_ADDRESS for w in wallets):
                wid = await db.add_managed_wallet(
                    owner_name=os.getenv("WALLET_OWNER_NAME", "Owner"),
                    chain="solana",
                    address=settings.SOLANA_WALLET_ADDRESS,
                    allocated_capital=seed,
                )
                await db.set_wallet_mode(wid, "LIVE")
        except Exception as e:
            logger.warning("Wallet registration skipped: %s", e)

    copy_engine = CopyEngine(
        db=db, market_data=market_data, token_checker=token_checker,
        signal_parser=signal_parser, trader_scorer=trader_scorer,
        risk_manager=risk_manager, paper_trader=engine,
    )

    auto_trader = AutoTrader(
        db=db, market_data=market_data, token_checker=token_checker,
        risk_manager=risk_manager, paper_trader=engine,
    )
    auto_trader.solana_trader = solana_trader

    # Rebuild the trader scout from the feed's buffered history. On a host with no
    # persistent disk this record is wiped every restart, and without it the bot has no
    # qualified traders to copy and trades nothing for hours.
    try:
        bf = await auto_trader.backfill_scout()
        if bf.get("closes"):
            logger.info("Trader scout seeded: %d closes over ~%.1fh, %d traders qualify",
                        bf["closes"], bf.get("hours", 0), bf.get("qualified", 0))
    except Exception as e:
        logger.warning("Scout backfill skipped: %s", e)

    bot = TelegramControlBot(db, engine, trader_scorer)
    bot.market_data = market_data
    bot.token_checker = token_checker
    bot.signal_parser = signal_parser
    bot.risk_manager = risk_manager
    bot.copy_engine = copy_engine
    bot.auto_trader = auto_trader
    bot.solana_trader = solana_trader
    event_callback = bot.set_event_callback()

    listener = SignalListener(copy_engine, on_event_callback=event_callback)

    # ---- Startup report ----
    portfolio = await db.get_portfolio()
    halted = await db.is_halted()
    logger.info("-------------------------------------------")
    logger.info("  FOMO Copy Trading Bot v3.0 — READY")
    logger.info("  Mode: %s", "LIVE (real on-chain swaps)" if live else "PAPER (simulated)")
    if live:
        logger.info("  Wallet: %s", settings.SOLANA_WALLET_ADDRESS)
        logger.info("  On-chain: %.6f SOL | $%.2f USDC",
                    on_chain_sol or 0.0, on_chain_usdc or 0.0)
        gas_ok = (on_chain_sol or 0) >= settings.GAS_FLOOR_SOL
        logger.info("  Gas: %s (floor %.4f SOL)",
                    "OK" if gas_ok else "BELOW FLOOR — keeper will top up",
                    settings.GAS_FLOOR_SOL)
    logger.info("  Book balance: $%.2f", float(portfolio["current_balance"]) if portfolio else 0.0)
    logger.info("  Max per position: $%.2f (hard cap) | %.0f%% of book",
                settings.MAX_POSITION_SIZE_USD, settings.MAX_POSITION_SIZE_PCT)
    logger.info("  Max positions: %d | Max exposure: %.0f%%",
                settings.MAX_OPEN_POSITIONS, settings.MAX_TOTAL_EXPOSURE_PCT)
    logger.info("  Killswitches: daily -%.0f%% | drawdown -%.0f%% | %d consecutive losses",
                settings.MAX_DAILY_LOSS_PCT, settings.MAX_DRAWDOWN_PCT,
                settings.MAX_CONSECUTIVE_LOSSES)
    logger.info("  Exit ladder: TP1 +%.0f%% (%.0f%%) -> TP2 +%.0f%% (%.0f%%) -> TP3 +%.0f%%",
                settings.TIERED_TP1_PCT, settings.TIERED_TP1_SELL_RATIO * 100,
                settings.TIERED_TP2_PCT, settings.TIERED_TP2_SELL_RATIO * 100,
                settings.TIERED_TP3_PCT)
    logger.info("  Signal freshness: %.0fs max | min whale size $%.0f",
                settings.MAX_SIGNAL_AGE_SECONDS, settings.MIN_WHALE_COST_BASIS_USD)
    if halted:
        logger.warning("  *** TRADING IS HALTED: %s — send /resume to enable ***",
                       await db.get_state("halt_reason", ""))

    # A host that sleeps is the single most dangerous deployment shape for this bot:
    # while it is down nothing stop-losses an open position.
    if os.getenv("PORT") and settings.KEEPALIVE_INTERVAL_SECONDS > 0:
        if settings.KEEPALIVE_URL:
            logger.info("  Keepalive: self-pinging %s every %.0fs",
                        settings.KEEPALIVE_URL, settings.KEEPALIVE_INTERVAL_SECONDS)
        else:
            logger.warning(
                "  *** NO KEEPALIVE URL. On a free web service this instance will sleep "
                "after ~15 min with no traffic, the websocket will drop and OPEN POSITIONS "
                "WILL NOT BE STOP-LOSSED. Set KEEPALIVE_URL (or RENDER_EXTERNAL_URL) and/or "
                "point an external uptime pinger at /health. ***"
            )
    logger.info("-------------------------------------------")

    # ---- Telegram ----
    from telegram.ext import Application, CommandHandler

    app = Application.builder().token(settings.TELEGRAM_BOT_TOKEN).build()

    commands = [
        ("start", bot._cmd_start),
        ("help", bot._cmd_help),
        ("status", bot._cmd_status),
        ("risk", bot._cmd_risk),
        ("portfolio", bot._cmd_portfolio),
        ("truth", bot._cmd_truth),
        ("ledger", bot._cmd_ledger),
        ("traders", bot._cmd_traders),
        ("trades", bot._cmd_trades),
        ("pnl", bot._cmd_pnl),
        ("positions", bot._cmd_positions),
        ("close", bot._cmd_close),
        ("halt", bot._cmd_halt),
        ("stop", bot._cmd_halt),
        ("resume", bot._cmd_resume),
        ("reconcile", bot._cmd_reconcile),
        ("reclaim", bot._cmd_reclaim),
        ("gas", bot._cmd_gas),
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
    # EVERY command is wrapped — no exceptions, no per-handler opt-in.
    for name, handler in commands:
        app.add_handler(CommandHandler(name, admin_only(handler)))

    if settings.MONITORED_CHANNELS:
        app.add_handler(listener.get_handler())
        logger.info("Signal listener active for: %s", ", ".join(settings.MONITORED_CHANNELS))

    bot.app = app
    auto_trader._notify_fn = event_callback
    engine.on_event_callback = event_callback

    tasks = [
        asyncio.create_task(auto_trade_loop(auto_trader, event_callback, db), name="auto_trader"),
        asyncio.create_task(auto_trader.start_realtime_feed(), name="fomo_ws_feed"),
        asyncio.create_task(price_update_loop(trader_scorer, market_data), name="price_updater"),
        asyncio.create_task(position_check_loop(engine, bot), name="position_checker"),
        asyncio.create_task(reconcile_loop(engine, bot), name="reconciler"),
        asyncio.create_task(gas_keeper_loop(solana_trader, bot, db), name="gas_keeper"),
        asyncio.create_task(daily_recap_loop(bot), name="daily_recap"),
        asyncio.create_task(keepalive_loop(bot), name="keepalive"),
    ]

    # Surface a crashed background task instead of letting it die silently.
    def _task_done(t: asyncio.Task):
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            logger.error("Background task '%s' died: %s", t.get_name(), exc, exc_info=exc)

    for t in tasks:
        t.add_done_callback(_task_done)

    runner = None
    port = int(os.getenv("PORT", "0"))
    if port > 0:
        try:
            runner = await start_health_server(port, db, market_data, auto_trader, risk_manager)
        except Exception as e:
            logger.error("Health server failed to bind port %d: %s", port, e)

    logger.info("Starting Telegram bot + auto trader...")

    try:
        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        logger.info("Bot is LIVE. Send /start on Telegram.")

        # One reconciliation pass before trusting any stored state.
        if live:
            try:
                rep = await engine.reconcile(fix_balance=True)
                if rep["phantom_closed"] or rep["orphans"] or rep.get("balance_adjusted"):
                    logger.warning("Startup reconcile: %s", rep["notes"])
            except Exception as e:
                logger.error("Startup reconcile failed: %s", e)

        await asyncio.Event().wait()

    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Shutting down...")
    except Exception as e:
        logger.error("Fatal error: %s", e, exc_info=True)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:
            pass

        if runner:
            try:
                await runner.cleanup()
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
