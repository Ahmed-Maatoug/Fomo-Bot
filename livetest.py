"""
Live dry-run of the trading core, in PAPER mode, against real market and signal data.

Runs the websocket feed, the scan loop and the position monitor for a fixed duration with
no Telegram app attached, so it cannot conflict with a deployed instance and cannot spend
real money. This is the end-to-end proof that signals arrive, gates apply, and positions
open and close.

    python livetest.py [seconds]
"""

import asyncio
import logging
import os
import sys

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "livetest")
os.environ.setdefault("TELEGRAM_ADMIN_CHAT_ID", "1")
os.environ["TRADING_MODE"] = "PAPER"
os.environ["DATABASE_PATH"] = "data/livetest.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
for noisy in ("aiohttp", "asyncio", "aiosqlite"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("LIVETEST")

from config import settings  # noqa: E402

settings.TRADING_MODE = "PAPER"

from core.auto_trader import AutoTrader  # noqa: E402
from core.market_data import MarketData  # noqa: E402
from core.paper_trader import TradeEngine  # noqa: E402
from core.risk_manager import RiskManager  # noqa: E402
from core.token_checker import TokenChecker  # noqa: E402
from database.db import Database  # noqa: E402


async def notify(event: dict):
    log.info("NOTIFY  %s  %s", event.get("action"), event.get("token_symbol") or "")


async def main(duration: float):
    for sfx in ("", "-wal", "-shm"):
        try:
            os.remove("data/livetest.db" + sfx)
        except FileNotFoundError:
            pass

    db = Database("data/livetest.db")
    await db.init_db()
    await db.init_portfolio(100.0)

    md = MarketData()
    tc = TokenChecker(md)
    rm = RiskManager(db)
    engine = TradeEngine(db, md)
    engine.on_event_callback = notify
    at = AutoTrader(db, md, tc, rm, engine)
    at._notify_fn = notify

    log.info("=" * 70)
    log.info("LIVE DRY RUN — PAPER mode, real signals, %.0fs", duration)
    log.info("book $100.00 | max position $%.2f | signal freshness %.0fs | min whale $%.0f",
             settings.MAX_POSITION_SIZE_USD, settings.MAX_SIGNAL_AGE_SECONDS,
             settings.MIN_WHALE_COST_BASIS_USD)
    log.info("=" * 70)

    await at.refresh_leaderboard()

    stop = asyncio.Event()

    async def scanner():
        # Force the first REST poll so we see candidates immediately rather than waiting
        # for the credit-budgeted interval.
        first = True
        while not stop.is_set():
            try:
                if first:
                    cands, exits = await at.process_alerts()
                    first = False
                    log.info("first REST poll: %d candidate(s), %d mirrored exit(s)",
                             len(cands), len(exits))
                    for c in cands:
                        log.info("  candidate @%s %s $%.0f (%.0fs old, score %.1f)",
                                 c["trader_handle"], c["token_symbol"],
                                 c["whale_cost_usd"], c["age_seconds"], c["trader_score"])
                    cands.sort(key=lambda c: -(c["trader_score"] * c.get("conviction", 1.0)))
                    for c in cands[:2]:
                        r = await at._copy_trade(c)
                        if r:
                            log.info("  OPENED #%s %s $%.2f @ $%.10f",
                                     r["trade_id"], r["token_symbol"],
                                     r["position_size"], r["entry_price"])
                else:
                    acts = await at.run_scan()
                    for a in acts:
                        log.info("scan action: %s %s", a.get("action"), a.get("token_symbol"))
                if at._skip_reasons:
                    log.info("skips: %s", at._skip_reasons)
                await asyncio.sleep(20)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error("scanner: %s", e, exc_info=True)
                await asyncio.sleep(10)

    async def monitor():
        while not stop.is_set():
            try:
                closed = await engine.check_and_close_positions()
                for c in closed:
                    log.info("CLOSED #%s %s  PnL $%+.4f (%+.2f%%)  %s",
                             c["trade_id"], c["token_symbol"],
                             c.get("total_pnl_usd", c["pnl_usd"]), c["pnl_pct"], c["status"])
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error("monitor: %s", e)
                await asyncio.sleep(5)

    tasks = [
        asyncio.create_task(at.start_realtime_feed(), name="ws"),
        asyncio.create_task(scanner(), name="scan"),
        asyncio.create_task(monitor(), name="monitor"),
    ]

    try:
        await asyncio.sleep(duration)
    finally:
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        log.info("=" * 70)
        log.info("RESULTS")
        port = await db.get_portfolio()
        perf = await db.get_realized_performance()
        openp = await db.get_open_trades()
        log.info("book balance      $%.4f (started $100.00)", port["current_balance"])
        log.info("closed trades     %d  |  win rate %.0f%%", perf["closed"], perf["win_rate"])
        log.info("open positions    %d", len(openp))
        for t in openp:
            log.info("   #%s %-10s size $%.2f entry $%.10f SL $%.10f stage %s",
                     t["id"], t["token_symbol"], t["position_size_usd"],
                     t["entry_price"], t["stop_loss_price"], t["is_scaled_out"] or 0)
        log.info("ledger:")
        for e in reversed(await db.get_ledger(12)):
            log.info("   %-18s %+9.4f -> $%s  %s", e["event"], e["delta_usd"],
                     f"{e['balance_after']:.2f}" if e["balance_after"] is not None else "-",
                     (e["detail"] or "")[:54])
        log.info("auto-trader stats:")
        for k, v in at.get_stats().items():
            log.info("   %-26s %s", k, v)
        log.info("=" * 70)

        await md.close()
        await tc.close()
        await at.close()


if __name__ == "__main__":
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 150.0
    asyncio.run(main(secs))
