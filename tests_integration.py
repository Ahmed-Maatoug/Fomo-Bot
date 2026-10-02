"""
End-to-end integration tests for the FOMO bot's trade lifecycle and risk gates.

These are regression tests for the specific defects that lost real money. Run with:

    python tests_integration.py

Everything runs in PAPER mode against a throwaway SQLite file. No network, no swaps.
"""

import asyncio
import os
import sys

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
os.environ.setdefault("TELEGRAM_ADMIN_CHAT_ID", "1")
os.environ["TRADING_MODE"] = "PAPER"
os.environ["DATABASE_PATH"] = "data/test_integration.db"

from config import settings  # noqa: E402
from core.paper_trader import TradeEngine  # noqa: E402
from core.risk_manager import RiskManager  # noqa: E402
from database.db import Database  # noqa: E402

settings.TRADING_MODE = "PAPER"

PASS, FAIL = [], []


def check(name: str, condition: bool, detail: str = ""):
    (PASS if condition else FAIL).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


class FakeMarketData:
    """Scripted prices so we can drive a position through the whole ladder."""

    def __init__(self):
        self.price = 1.0
        self.liquidity = 500_000.0
        self.confidence = "high"

    async def get_token_price(self, addr, chain="solana", require_consensus=False, use_cache=True):
        if self.price is None:
            return None
        if require_consensus and self.confidence != "high":
            return None
        return {
            "price_usd": self.price,
            "liquidity_usd": self.liquidity,
            "price_change_5m": 0.0,
            "price_change_1h": 0.0,
            "symbol": "TEST",
            "confidence": self.confidence,
            "sources": ["jupiter", "dexscreener"],
            "source_spread_pct": 0.1,
        }

    async def get_sol_price_usd(self):
        return 122.0

    def invalidate(self, addr=None):
        pass


async def fresh_db(path="data/test_integration.db", balance=100.0):
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass
    db = Database(path)
    await db.init_db()
    await db.init_portfolio(balance)
    return db


async def open_test_position(db, engine, md, size=5.0, entry=1.0, sl_pct=15.0, symbol="TEST",
                             addr="MINT_TEST"):
    md.price = entry
    trader = await db.get_or_create_trader("whale", "whale", "FOMO: @whale", "fomo.family")
    sid = await db.add_signal(trader["id"], 0, "fomo.family", addr, symbol, "solana",
                              "BUY", entry, False, md.liquidity, "test")
    return await engine.open_position(
        signal_id=sid, trader_id=trader["id"], token_address=addr, token_symbol=symbol,
        chain="solana", entry_price=entry, position_size_usd=size,
        stop_loss_price=entry * (1 - sl_pct / 100),
        take_profit_price=entry * (1 + settings.TIERED_TP3_PCT / 100),
    )


# ──────────────────────────────────────────────

async def test_position_cap_blocks_all_in():
    """
    THE REGRESSION TEST THAT MATTERS MOST.

    On 2026-10-02 06:56 UTC the bot spent $96.23 — 100% of the wallet — on one memecoin,
    because fabricated scale-out profits had inflated the book balance to ~$2,566 and
    sizing is a percentage of that number. MAX_POSITION_SIZE_USD must make that
    impossible regardless of how corrupted the balance is.
    """
    print("\n[1] Hard position cap vs a corrupted book balance")
    db = await fresh_db(balance=2566.21)       # the exact inflated balance we reconstructed
    rm = RiskManager(db)

    size = rm.calculate_position_size(trust_score=85, current_balance=2566.21)
    check("size is capped at MAX_POSITION_SIZE_USD",
          size <= settings.MAX_POSITION_SIZE_USD,
          f"${size:.2f} <= ${settings.MAX_POSITION_SIZE_USD:.2f}")
    check("size is nowhere near the old $96.23",
          size < 20.0, f"${size:.2f}")

    # And the gate refuses an oversized request even if sizing were bypassed.
    ok, reason = await rm.should_take_trade(
        signal={"token_address": "X"},
        safety_check={"is_safe": True, "is_honeypot": False, "risk_level": "LOW", "reasons": []},
        trust_score=85, position_size_usd=96.23,
    )
    check("gate rejects a $96.23 position outright", not ok, reason)


async def test_risk_gates():
    print("\n[2] Risk gates")
    db = await fresh_db(balance=100.0)
    rm = RiskManager(db)
    safe = {"is_safe": True, "is_honeypot": False, "risk_level": "LOW", "reasons": []}

    ok, _ = await rm.should_take_trade({"token_address": "A"}, safe, 85, position_size_usd=5)
    check("a normal trade is allowed", ok)

    ok, reason = await rm.should_take_trade(
        {"token_address": "A"},
        {"is_safe": False, "is_honeypot": True, "risk_level": "HIGH", "reasons": ["rug"]},
        85, position_size_usd=5)
    check("honeypot is blocked", not ok, reason)

    ok, reason = await rm.should_take_trade({"token_address": "A"}, safe, 40, position_size_usd=5)
    check("low trust score is blocked", not ok, reason)

    ok, reason = await rm.should_take_trade({"token_address": "A"}, safe, 85, position_size_usd=500)
    check("position larger than the book is blocked", not ok, reason)

    await db.set_halted(True, "test halt")
    ok, reason = await rm.should_take_trade({"token_address": "A"}, safe, 85, position_size_usd=5)
    check("halt flag blocks everything", not ok, reason)
    await db.set_halted(False, "")

    # Daily-loss killswitch — the check that had NEVER run before.
    tr = await db.get_or_create_trader("w", "w", "w", "fomo.family")
    for i in range(3):
        sid = await db.add_signal(tr["id"], 0, "c", f"M{i}", "T", "solana", "BUY", 1.0, False, 0, "")
        tid = await db.add_paper_trade(sid, tr["id"], f"M{i}", "T", "solana", 1.0, 10.0, 0.9, 1.3)
        await db.debit_for_open(10.0, tid, "t")
        await db.close_paper_trade(tid, 0.7, -3.5, -35.0, "CLOSED_SL")
    daily = await rm.get_daily_pnl()
    ok, reason = await rm.should_take_trade({"token_address": "Z"}, safe, 85, position_size_usd=5)
    check("daily-loss killswitch trips and blocks",
          not ok and "daily loss" in reason.lower(),
          f"daily PnL ${daily:.2f} -> {reason}")
    check("killswitch persisted the halt", await db.is_halted())


async def test_full_ladder():
    """Open -> TP1 (bank 40%) -> TP2 (bank 30%) -> TP3, with correct money at each step."""
    print("\n[3] Full scale-out ladder")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)

    tid = await open_test_position(db, engine, md, size=10.0, entry=1.0)
    check("position opened", bool(tid), f"trade #{tid}")

    p = await db.get_portfolio()
    check("capital was debited", abs(p["current_balance"] - 90.0) < 0.01,
          f"${p['current_balance']:.2f}")

    # Targets must be computed from the REAL entry (paper mode models slippage, so the
    # fill is a little above 1.0), otherwise the ladder thresholds are missed by a hair.
    entry = float((await db.get_open_trades())[0]["entry_price"])

    def at(pct):
        return entry * (1 + pct / 100)

    # Just past TP1, but below TP2
    md.price = at(settings.TIERED_TP1_PCT + 5)
    await engine.check_and_close_positions()
    t = (await db.get_open_trades())[0]
    check(f"TP1 fired at +{settings.TIERED_TP1_PCT + 5:.0f}%", t["is_scaled_out"] == 1,
          f"stage={t['is_scaled_out']}")
    check("TP1 moved SL to breakeven", abs(t["stop_loss_price"] - t["entry_price"]) < 1e-9)
    check("TP1 banked a partial profit", t["partial_pnl_usd"] > 0,
          f"${t['partial_pnl_usd']:.4f}")

    # Just past TP2
    md.price = at(settings.TIERED_TP2_PCT + 5)
    await engine.check_and_close_positions()
    t = (await db.get_open_trades())[0]
    check(f"TP2 fired at +{settings.TIERED_TP2_PCT + 5:.0f}%", t["is_scaled_out"] == 2,
          f"stage={t['is_scaled_out']}")
    check("TP2 locked SL above entry",
          t["stop_loss_price"] > t["entry_price"],
          f"SL ${t['stop_loss_price']:.4f} vs entry ${t['entry_price']:.4f}")

    # Past TP3 -> closes the runner
    md.price = at(settings.TIERED_TP3_PCT + 5)
    closed = await engine.check_and_close_positions()
    check("TP3 closed the position", len(closed) == 1 and closed[0]["status"] == "CLOSED_TP3",
          closed[0]["status"] if closed else "none closed")
    check("no open positions remain", len(await db.get_open_trades()) == 0)

    p = await db.get_portfolio()
    check("book ended profitable", p["current_balance"] > 100.0,
          f"${p['current_balance']:.2f}")
    check("total_pnl_usd includes the banked scale-outs",
          abs(p["total_pnl_usd"] - (p["current_balance"] - 100.0)) < 0.01,
          f"pnl ${p['total_pnl_usd']:.4f} vs balance delta "
          f"${p['current_balance'] - 100.0:.4f}")


async def test_trail_does_not_preempt_ladder():
    """
    The old config activated the trail at +10% while TP1 sat at +20%, and the SL check ran
    first — so any 5% retrace closed 100% of the position before TP1 could fire. Not one
    of 26 historical trades ever scaled out. The trail must now engage only after TP1.
    """
    print("\n[4] Trailing stop must not pre-empt TP1")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    tid = await open_test_position(db, engine, md, size=10.0, entry=1.0)

    md.price = 1.15                     # +15%: above the OLD trail activation, below TP1
    await engine.check_and_close_positions()
    md.price = 1.09                     # a >5% retrace from the high
    closed = await engine.check_and_close_positions()

    check("position survived a retrace below TP1", len(closed) == 0,
          "closed early" if closed else "still open")
    t = await db.get_open_trades()
    check("still open and unscaled", len(t) == 1 and (t[0]["is_scaled_out"] or 0) == 0)


async def test_trail_protects_after_tp1():
    print("\n[5] Trailing stop protects gains after TP1")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    await open_test_position(db, engine, md, size=10.0, entry=1.0)

    md.price = 1.25                                   # TP1
    await engine.check_and_close_positions()
    md.price = 1.40                                   # above trail activation (+28%)
    await engine.check_and_close_positions()
    t = (await db.get_open_trades())[0]
    trailed_sl = t["stop_loss_price"]
    check("trail ratcheted the SL above breakeven", trailed_sl > t["entry_price"],
          f"SL ${trailed_sl:.4f}")
    check("trailed SL was PERSISTED to the DB", trailed_sl > 1.0,
          "survives a restart")

    md.price = 1.20                                   # retrace into the trailed stop
    closed = await engine.check_and_close_positions()
    check("trail closed the position in profit",
          len(closed) == 1 and closed[0]["status"] == "CLOSED_TRAIL",
          closed[0]["status"] if closed else "none")
    check("the close was profitable overall",
          closed and closed[0]["total_pnl_usd"] > 0,
          f"${closed[0]['total_pnl_usd']:+.4f}" if closed else "")


async def test_stop_loss():
    print("\n[6] Stop loss")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    await open_test_position(db, engine, md, size=10.0, entry=1.0, sl_pct=15.0)

    md.price = 0.80
    closed = await engine.check_and_close_positions()
    check("stop loss fired", len(closed) == 1 and closed[0]["status"] == "CLOSED_SL",
          closed[0]["status"] if closed else "none")
    check("loss is bounded near the stop distance",
          closed and -45 < closed[0]["pnl_pct"] < -5,
          f"{closed[0]['pnl_pct']:.1f}%" if closed else "")
    p = await db.get_portfolio()
    check("book reflects the loss", p["current_balance"] < 100.0, f"${p['current_balance']:.2f}")


async def test_unreliable_price_does_not_trigger_exit():
    """
    A price our two sources disagree about must never trigger an exit. The decimals bug
    produced a 1000x-wrong price that instantly fired the whole ladder; a 16,000x-wrong
    DexScreener pair would instantly fire the stop loss.
    """
    print("\n[7] Low-confidence prices must not trigger exits")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    await open_test_position(db, engine, md, size=10.0, entry=1.0)

    md.price = 0.001            # a 1000x-wrong price...
    md.confidence = "low"       # ...that the sources disagree about
    closed = await engine.check_and_close_positions()
    check("no exit on a low-confidence price", len(closed) == 0,
          "exited on bad data" if closed else "held")
    check("position still open", len(await db.get_open_trades()) == 1)

    md.price = None             # total price outage
    closed = await engine.check_and_close_positions()
    check("no exit when price is unavailable", len(closed) == 0)
    check("position still open", len(await db.get_open_trades()) == 1)


async def test_no_double_settlement():
    print("\n[8] Double-settlement protection")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    tid = await open_test_position(db, engine, md, size=10.0, entry=1.0)

    entry = float((await db.get_open_trades())[0]["entry_price"])
    md.price = entry * (1 + (settings.TIERED_TP3_PCT + 10) / 100)
    results = await asyncio.gather(
        engine.check_and_close_positions(),
        engine.manual_close(tid),
        return_exceptions=True,
    )
    settled = sum(
        (len(r) if isinstance(r, list) else (1 if isinstance(r, dict) and r else 0))
        for r in results if not isinstance(r, Exception)
    )
    check("the position settled exactly once", settled == 1, f"settled {settled} times")

    p = await db.get_portfolio()
    ledger = await db.get_ledger(30)
    closes = [e for e in ledger if e["event"].startswith("CLOSE_")]
    check("exactly one CLOSE ledger entry", len(closes) == 1, f"{len(closes)} entries")
    check("book credited once only", p["current_balance"] < 100.0 + 10.0 * 3,
          f"${p['current_balance']:.2f}")


async def test_exposure_and_duplicates():
    print("\n[9] Exposure ceiling and duplicate-token guard")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    rm = RiskManager(db)
    safe = {"is_safe": True, "is_honeypot": False, "risk_level": "LOW", "reasons": []}

    await open_test_position(db, engine, md, size=10.0, entry=1.0, addr="DUP", symbol="DUP")
    ok, reason = await rm.should_take_trade({"token_address": "DUP"}, safe, 85, position_size_usd=5)
    check("duplicate token is blocked", not ok, reason)

    for i in range(4):
        await open_test_position(db, engine, md, size=10.0, entry=1.0,
                                 addr=f"X{i}", symbol=f"X{i}")
    ok, reason = await rm.should_take_trade({"token_address": "NEW"}, safe, 85, position_size_usd=5)
    check("max open positions is enforced", not ok, reason)


async def test_balance_never_negative():
    print("\n[10] Book balance can never go negative")
    db = await fresh_db(balance=10.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)

    tid = await open_test_position(db, engine, md, size=50.0, entry=1.0)
    check("oversized open was refused", tid == 0, f"returned {tid}")
    p = await db.get_portfolio()
    check("balance untouched and non-negative", abs(p["current_balance"] - 10.0) < 1e-9,
          f"${p['current_balance']:.2f}")

    results = await asyncio.gather(*[
        open_test_position(db, engine, md, size=4.0, entry=1.0, addr=f"C{i}", symbol=f"C{i}")
        for i in range(6)
    ])
    opened = sum(1 for r in results if r)
    p = await db.get_portfolio()
    check("concurrent opens cannot overdraw", p["current_balance"] >= 0,
          f"{opened} opened, balance ${p['current_balance']:.2f}")


async def test_mirror_whale_sell():
    """
    When the trader we copied exits, we exit too.

    v2.5 copied entries only and then applied its own invented exit ladder, so it was
    never actually running the strategy it claimed to copy.
    """
    print("\n[11] Mirroring a whale's exit")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)

    from core.auto_trader import AutoTrader
    from core.token_checker import TokenChecker
    at = AutoTrader(db, md, TokenChecker(md), RiskManager(db), engine)

    tid = await open_test_position(db, engine, md, size=10.0, entry=1.0,
                                   addr="MIRROR_MINT", symbol="MIRR")
    # The whale's own position was $20,000; ours is $10.
    await db.set_trade_handle(tid, "whale", whale_entry_usd=20_000.0)
    check("position opened and attributed to the whale", bool(tid))

    md.price = 1.10
    # A $50 trim out of their $20,000 position (0.25%) must NOT dump our position.
    exits = await at._mirror_sell("whale", "MIRROR_MINT", 50.0, "MIRR")
    check("a tiny whale trim is ignored", len(exits) == 0,
          "closed on a trim" if exits else "held")

    # A sell from a DIFFERENT trader must not touch our position either.
    exits = await at._mirror_sell("someone_else", "MIRROR_MINT", 20_000.0, "MIRR")
    check("another trader's sell is ignored", len(exits) == 0)

    # The trader we actually followed exits -> so do we.
    # They exit $15,000 of their $20,000 position (75%) — a real exit.
    exits = await at._mirror_sell("whale", "MIRROR_MINT", 15_000.0, "MIRR")
    check("our whale's real exit is mirrored", len(exits) == 1,
          exits[0]["status"] if exits else "nothing closed")
    check("closed with the whale-exit status",
          exits and exits[0]["status"] == "CLOSED_WHALE_EXIT")
    check("position is gone", len(await db.get_open_trades()) == 0)
    p = await db.get_portfolio()
    check("profit was realized on the mirrored exit", p["current_balance"] > 100.0,
          f"${p['current_balance']:.2f}")


async def test_trader_scoring_discriminates():
    """
    The old trust score was assigned from follower buckets with a floor of 62 against a
    threshold of 60 — it could never reject anyone. The new score must actually reject.
    """
    print("\n[12] Trader quality scoring must reject weak traders")
    from core.auto_trader import AutoTrader
    s = AutoTrader._score_trader

    strong = s(1_733_460, 953_483, 266, 54_474)     # 182% edge
    good = s(80_525, 340_000, 1_201, 32_468)        # 24% edge
    thin = s(431_193, 17_623_663, 4_573, 316_030)   # 2.4% edge, huge volume
    nopnl = s(0, 100_000, 485, 12_013)              # no realized PnL
    tiny = s(500, 10_000, 6, 2)                     # 6 trades

    print(f"      strong={strong}  good={good}  thin_edge={thin}  no_pnl={nopnl}  tiny={tiny}")
    check("a high-edge trader qualifies", strong >= settings.MIN_TRUST_SCORE_TO_COPY)
    check("a good-edge trader qualifies", good >= settings.MIN_TRUST_SCORE_TO_COPY)
    check("a thin-edge trader is REJECTED", thin < settings.MIN_TRUST_SCORE_TO_COPY,
          f"{thin} < {settings.MIN_TRUST_SCORE_TO_COPY}")
    check("a trader with no PnL is REJECTED", nopnl < settings.MIN_TRUST_SCORE_TO_COPY)
    check("a tiny-sample trader is REJECTED", tiny < settings.MIN_TRUST_SCORE_TO_COPY)
    check("the floor is not trivially clearable",
          min(thin, nopnl, tiny) < settings.MIN_TRUST_SCORE_TO_COPY <= max(strong, good))


async def test_rpc_outage_cannot_zero_the_book():
    """
    REGRESSION: the first live deploy wiped a healthy $93.70 book to $0.00.

    The public RPC returned 429, get_token_balance reported a clean 0.0, and
    reconciliation believed the wallet was empty and "corrected" the book to zero —
    which bricks trading entirely. An outage must never be readable as an empty wallet.
    """
    print("\n[13] An RPC outage must not zero the book")
    db = await fresh_db(balance=93.70)
    md = FakeMarketData()

    class DeadRPC:
        """Every RPC call fails, exactly like a rate-limited host."""
        async def get_usdc_balance(self, addr):
            return None                      # unreadable, NOT zero
        async def get_token_balance(self, addr, mint):
            return {"ui_amount": 0.0, "raw_amount": 0, "decimals": 0,
                    "program": None, "ok": False}
        async def list_nonempty_token_accounts(self, addr):
            return []

    class ZeroRPC(DeadRPC):
        """RPC answers, but reports a zero balance against a funded book."""
        async def get_usdc_balance(self, addr):
            return 0.0
        async def get_token_balance(self, addr, mint):
            return {"ui_amount": 0.0, "raw_amount": 0, "decimals": 0,
                    "program": None, "ok": True}

    engine = TradeEngine(db, md, solana_trader=DeadRPC())
    settings.TRADING_MODE = "LIVE"
    settings.SOLANA_WALLET_ADDRESS = "TESTWALLET"
    try:
        rep = await engine.reconcile(fix_balance=True)
        p = await db.get_portfolio()
        check("unreadable balance leaves the book untouched",
              abs(p["current_balance"] - 93.70) < 1e-9, f"${p['current_balance']:.2f}")
        check("the failure is reported rather than silently applied",
              any("could not be read" in e for e in rep["errors"]),
              "; ".join(rep["errors"])[:70])

        engine2 = TradeEngine(db, md, solana_trader=ZeroRPC())
        rep2 = await engine2.reconcile(fix_balance=True)
        p = await db.get_portfolio()
        check("a $0.00 read against a funded book is refused",
              abs(p["current_balance"] - 93.70) < 1e-9, f"${p['current_balance']:.2f}")
        check("that refusal is reported too",
              any("bad read" in e for e in rep2["errors"]),
              "; ".join(rep2["errors"])[:70])
    finally:
        settings.TRADING_MODE = "PAPER"


async def test_phantom_detection_needs_a_real_read():
    """A rate-limited balance read must never close a live position as 'phantom'."""
    print("\n[14] Phantom detection requires a genuine read")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()

    class DeadRPC:
        async def get_usdc_balance(self, addr): return None
        async def get_token_balance(self, addr, mint):
            return {"ui_amount": 0.0, "raw_amount": 0, "decimals": 0,
                    "program": None, "ok": False}
        async def list_nonempty_token_accounts(self, addr): return []

    engine = TradeEngine(db, md, solana_trader=DeadRPC())
    tid = await open_test_position(db, engine, md, size=10.0, entry=1.0, addr="LIVEMINT")
    async with db._connect() as conn:
        await conn.execute("UPDATE paper_trades SET is_live = 1, opened_at = '2020-01-01 00:00:00' WHERE id = ?", (tid,))
        await conn.commit()

    settings.TRADING_MODE = "LIVE"
    settings.SOLANA_WALLET_ADDRESS = "TESTWALLET"
    try:
        rep = await engine.reconcile(fix_balance=False)
        check("no position closed on an unreadable balance", rep["phantom_closed"] == 0,
              f"closed {rep['phantom_closed']}")
        check("the position is still open", len(await db.get_open_trades()) == 1)
        check("the skip is reported", any("unknown" in e for e in rep["errors"]),
              "; ".join(rep["errors"])[:70])
    finally:
        settings.TRADING_MODE = "PAPER"


async def main():
    print("=" * 78)
    print("FOMO BOT — INTEGRATION TESTS (PAPER mode, throwaway DB, no network)")
    print("=" * 78)

    for t in (test_position_cap_blocks_all_in, test_risk_gates, test_full_ladder,
              test_trail_does_not_preempt_ladder, test_trail_protects_after_tp1,
              test_stop_loss, test_unreliable_price_does_not_trigger_exit,
              test_no_double_settlement, test_exposure_and_duplicates,
              test_balance_never_negative, test_mirror_whale_sell,
              test_trader_scoring_discriminates,
              test_rpc_outage_cannot_zero_the_book,
              test_phantom_detection_needs_a_real_read):
        try:
            await t()
        except Exception as e:
            import traceback
            FAIL.append(t.__name__)
            print(f"  ERROR in {t.__name__}: {type(e).__name__}: {e}")
            traceback.print_exc(limit=6)

    print("\n" + "=" * 78)
    print(f"RESULT: {len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("\nFailures:")
        for f in FAIL:
            print(f"  - {f}")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
