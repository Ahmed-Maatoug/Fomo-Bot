"""
End-to-end integration tests for the FOMO bot's trade lifecycle and risk gates.

These are regression tests for the specific defects that lost real money. Run with:

    python tests_integration.py

Everything runs in PAPER mode against a throwaway SQLite file. No network, no swaps.
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

import aiosqlite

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

    # The ceiling now steps up with the account (POSITION_SIZE_MILESTONES), so the
    # contract is "never above the ceiling for this book", not "never above one constant".
    ceiling = rm.max_position_usd(2566.21)
    check("size never exceeds the ceiling for this book size",
          size <= ceiling + 1e-9, f"${size:.2f} <= ${ceiling:.2f}")
    check("the ceiling itself is bounded by the milestone table",
          ceiling <= settings.MAX_POSITION_SIZE_USD_CEILING + 1e-9,
          f"${ceiling:.2f} <= ${settings.MAX_POSITION_SIZE_USD_CEILING:.2f}")
    check("size is nowhere near the old $96.23",
          size < 20.0, f"${size:.2f}")

    # The property that actually mattered in the incident: the BOOK was fiction, the
    # wallet was not. A fabricated balance must not authorise a meaningful slice of the
    # real wallet.
    REAL_WALLET = 95.0
    check("a fabricated book cannot risk a large share of the REAL wallet",
          size <= REAL_WALLET * 0.25,
          f"${size:.2f} is {size / REAL_WALLET * 100:.0f}% of a real ${REAL_WALLET:.0f} "
          f"wallet (was 100%)")

    # Scaling must be driven by milestones, never by the raw balance: a book claiming
    # $1,000,000 must size exactly the same as one at the top milestone.
    check("an absurd balance cannot scale the ceiling past the table",
          rm.max_position_usd(1_000_000.0) <= settings.MAX_POSITION_SIZE_USD_CEILING + 1e-9,
          f"${rm.max_position_usd(1_000_000.0):.2f}")
    check("sizing steps with milestones, not with the balance",
          rm.max_position_usd(1_000_000.0) == rm.max_position_usd(
              settings.POSITION_SIZE_MILESTONES[-1][0]),
          "a $1M book sizes the same as the top milestone")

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
    """
    Walk the whole configured ladder, tier by tier, checking the money at each step.

    Written against settings.TP_LADDER rather than three hardcoded tiers, so changing the
    ladder changes what this verifies instead of silently invalidating it. The contract
    at every tier: the stage advances by exactly one, profit is banked, and the stop
    ratchets UP and never down.
    """
    print("\n[3] Full scale-out ladder (%d tiers)" % len(settings.TP_LADDER))
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)

    tid = await open_test_position(db, engine, md, size=10.0, entry=1.0)
    check("position opened", bool(tid), f"trade #{tid}")
    p = await db.get_portfolio()
    check("capital was debited", abs(p["current_balance"] - 90.0) < 0.01,
          f"${p['current_balance']:.2f}")

    # Targets come off the REAL fill (paper mode models slippage), or the thresholds are
    # missed by a hair.
    entry = float((await db.get_open_trades())[0]["entry_price"])

    def at(pct):
        return entry * (1 + pct / 100)

    ladder = settings.TP_LADDER
    prev_sl = 0.0
    for idx, (trigger, bank, lock) in enumerate(ladder, start=1):
        md.price = at(trigger + 2)
        closed = await engine.check_and_close_positions()
        open_now = await db.get_open_trades()

        if idx < len(ladder):
            check(f"TP{idx} fired at +{trigger:.0f}%",
                  open_now and open_now[0]["is_scaled_out"] == idx,
                  f"stage={open_now[0]['is_scaled_out'] if open_now else 'closed'}")
            t = open_now[0]
            check(f"TP{idx} banked profit", t["partial_pnl_usd"] > 0,
                  f"${t['partial_pnl_usd']:.4f}")
            sl = float(t["stop_loss_price"])
            expected = entry * (1 + lock / 100)
            check(f"TP{idx} moved the stop to +{lock:.0f}% or better",
                  sl >= expected - 1e-9,
                  f"SL ${sl:.6f} vs expected ${expected:.6f}")
            check(f"TP{idx} never lowered the stop", sl >= prev_sl - 1e-9,
                  f"${sl:.6f} vs previous ${prev_sl:.6f}")
            prev_sl = sl
        else:
            check(f"the final tier (+{trigger:.0f}%) closes the position",
                  len(closed) == 1 and closed[0]["status"] == f"CLOSED_TP{idx}",
                  closed[0]["status"] if closed else "nothing closed")
            check("no open positions remain", len(open_now) == 0)

    p = await db.get_portfolio()
    check("book ended profitable", p["current_balance"] > 100.0,
          f"${p['current_balance']:.2f}")
    check("total_pnl_usd includes every banked tier",
          abs(p["total_pnl_usd"] - (p["current_balance"] - 100.0)) < 0.01,
          f"pnl ${p['total_pnl_usd']:.4f} vs balance delta "
          f"${p['current_balance'] - 100.0:.4f}")


async def test_ladder_survives_a_price_gap():
    """
    A token can gap past several tiers between two five-second polls. Every crossed tier
    must still fire, in order, each banking its share and ratcheting the stop — skipping
    straight to the highest one would leave the earlier tiers' profit unbanked.
    """
    print("\n[3b] A price gap must fire every tier it crossed")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    await open_test_position(db, engine, md, size=10.0, entry=1.0)
    entry = float((await db.get_open_trades())[0]["entry_price"])

    ladder = settings.TP_LADDER
    target_idx = min(3, len(ladder) - 1)          # gap straight past tier 3
    md.price = entry * (1 + (ladder[target_idx - 1][0] + 2) / 100)

    await engine.check_and_close_positions()
    t = (await db.get_open_trades())[0]
    check(f"a gap to +{ladder[target_idx - 1][0]:.0f}% advanced to stage {target_idx}",
          t["is_scaled_out"] == target_idx, f"stage={t['is_scaled_out']}")
    check("every crossed tier banked, not just the last",
          t["partial_pnl_usd"] > 0, f"${t['partial_pnl_usd']:.4f}")
    expected_sl = entry * (1 + ladder[target_idx - 1][2] / 100)
    check("the stop reflects the HIGHEST tier crossed",
          float(t["stop_loss_price"]) >= expected_sl - 1e-9,
          f"SL ${float(t['stop_loss_price']):.6f} vs ${expected_sl:.6f}")

    # Banking is quoted against the ORIGINAL position, so after N tiers the remaining
    # size must equal 1 - sum(banked) of what we started with.
    banked = sum(b for _, b, _ in ladder[:target_idx])
    remaining = float(t["position_size_usd"])
    check("the remaining size matches the ladder's arithmetic",
          abs(remaining - 10.0 * (1 - banked)) < 10.0 * 0.06,
          f"${remaining:.2f} left, ladder implies ~${10.0 * (1 - banked):.2f}")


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


async def test_unreliable_price_protects_but_does_not_profit_take():
    """
    Two layers, two different jobs.

    LAYER 1 - MarketData._merge: an order-of-magnitude disagreement is not volatility,
    it is the decimals (1000x) / bad-pair (16,000x) bug signature. No usable price.

    LAYER 2 - the engine: a merely *noisy* disagreement must not BANK a tier, but it must
    still protect the position. The old behaviour skipped the position entirely, which
    left it with no stop loss at all while Jupiter and DexScreener differed by 12-33% on
    a fast mover. An uncertain stop costs a little; no stop costs the whole position.
    """
    print("\n[7] Low-confidence prices: protect, never profit-take")

    # ---- Layer 1: the decimals bug never reaches the engine at all ----
    from core.market_data import MarketData, UNUSABLE_SPREAD_PCT, CONSENSUS_TOLERANCE_PCT
    md_real = MarketData()
    jup = {"price_usd": 1.0, "source": "jupiter", "decimals": 6}
    dex_1000x = {"price_usd": 0.001, "source": "dexscreener", "symbol": "TEST",
                 "liquidity_usd": 500_000.0}
    check("a 1000x source disagreement yields NO price",
          md_real._merge("MINT_TEST", jup, dex_1000x, require_consensus=False) is None)
    check("market_data tolerance comes from settings",
          CONSENSUS_TOLERANCE_PCT == settings.PRICE_CONSENSUS_TOLERANCE_PCT,
          f"{CONSENSUS_TOLERANCE_PCT} vs {settings.PRICE_CONSENSUS_TOLERANCE_PCT}")

    # A noisy-but-plausible disagreement stays usable, and takes the CONSERVATIVE side.
    dex_noisy = dict(dex_1000x, price_usd=1.0 * (1 + (CONSENSUS_TOLERANCE_PCT + 10) / 100))
    noisy = md_real._merge("MINT_TEST", jup, dex_noisy, require_consensus=False)
    check("a noisy disagreement still prices the position",
          noisy is not None and noisy["confidence"] == "low")
    check("and it uses the LOWER of the two prices",
          noisy and abs(noisy["price_usd"] - 1.0) < 1e-12, f"{noisy['price_usd'] if noisy else '?'}")
    check("while opening a position still requires consensus",
          md_real._merge("MINT_TEST", jup, dex_noisy, require_consensus=True) is None)

    # ---- Layer 2: the engine, on a low-confidence price ----
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    await open_test_position(db, engine, md, size=10.0, entry=1.0, sl_pct=15.0)
    entry = float((await db.get_open_trades())[0]["entry_price"])

    # Above the stop AND above TP1: hold, and bank nothing.
    md.price = entry * (1 + (settings.TIERED_TP1_PCT + 10) / 100)
    md.confidence = "low"
    closed = await engine.check_and_close_positions()
    t = await db.get_open_trades()
    check("no exit above the stop on a low-confidence price", len(closed) == 0,
          "exited on bad data" if closed else "held")
    check("and NO profit-taking on a low-confidence price",
          len(t) == 1 and (t[0]["is_scaled_out"] or 0) == 0,
          f"stage={t[0]['is_scaled_out'] if t else '?'}")

    # Below the stop: the stop MUST fire even though the price is uncertain.
    md.price = entry * 0.70
    closed = await engine.check_and_close_positions()
    check("the stop loss DOES fire on a low-confidence price",
          len(closed) == 1 and closed[0]["status"] == "CLOSED_SL",
          closed[0]["status"] if closed else "nothing closed")
    check("position is closed", len(await db.get_open_trades()) == 0)

    # ---- No price at all: never act on nothing ----
    db2 = await fresh_db(balance=100.0)
    md2 = FakeMarketData()
    eng2 = TradeEngine(db2, md2)
    await open_test_position(db2, eng2, md2, size=10.0, entry=1.0)
    md2.price = None
    closed = await eng2.check_and_close_positions()
    check("no exit when price is unavailable", len(closed) == 0)
    check("position still open", len(await db2.get_open_trades()) == 1)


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


async def test_scout_score_respects_sample_size():
    """
    The scout is now the primary way a trader becomes copyable, so its score directly
    sets position size (>=90 full, >=80 0.85x, >=70 0.65x, >=60 0.45x, below 60 no trade).

    The first version ADDED a sample-size bonus, which let a trader with 4 observed
    closes and 4 wins score 91 — identical sizing to a leaderboard pro with 3,886
    trades. Four data points is noise. Sample size must SCALE the edge, so a thin record
    can still be copied but only at the smallest size.
    """
    print("\n[15] Scout score must scale with how much we have actually watched")
    from core.auto_trader import AutoTrader
    f = AutoTrader._scout_score
    floor = settings.MIN_SCOUT_SCORE

    thin_perfect = f(4, 4, 4_000, 0)         # flawless, but only 4 closes
    medium = f(10, 7, 9_000, 2_000)
    long_proven = f(40, 28, 40_000, 12_000)
    loser = f(10, 3, 3_000, 7_000)
    coinflip = f(4, 2, 2_000, 1_800)

    print(f"      thin_perfect={thin_perfect}  medium={medium}  "
          f"long_proven={long_proven}  loser={loser}  coinflip={coinflip}")

    check("a flawless but thin record can be copied", thin_perfect >= floor,
          f"{thin_perfect} >= {floor}")
    check("...but only at the SMALLEST size tier", thin_perfect < 70.0,
          f"{thin_perfect} must stay under the 0.65x tier")
    check("a longer record of the same quality scores higher",
          long_proven > medium > thin_perfect,
          f"{long_proven} > {medium} > {thin_perfect}")
    check("full size requires a long watched record", long_proven >= 90.0,
          f"{long_proven}")
    check("a losing trader is rejected", loser < floor, f"{loser} < {floor}")
    check("a coinflip trader is rejected", coinflip < floor, f"{coinflip} < {floor}")
    check("no sample size rescues a negative edge", f(200, 60, 30_000, 90_000) < floor)

    # Sizing must actually follow the score, or scoring is decorative.
    rm = RiskManager(await fresh_db(balance=100.0))
    thin_size = rm.calculate_position_size(trust_score=thin_perfect, current_balance=100.0)
    proven_size = rm.calculate_position_size(trust_score=long_proven, current_balance=100.0)
    check("a thin-record trader is sized smaller than a proven one",
          0 < thin_size < proven_size, f"${thin_size:.2f} vs ${proven_size:.2f}")


async def test_every_quality_tier_can_actually_trade():
    """
    REGRESSION, measured on the real $89.74 book on 2026-10-03.

    MAX_POSITION_SIZE_PCT was 5%, which truncated every position below its risk-implied
    size and pushed the lower quality tiers under MIN_POSITION_SIZE_USD. The scout tier
    (score 60-69) sized to $2.02 at a full book and was BLOCKED at $80 and below - so
    the bot's primary signal source could open one position and then never again, with
    the only symptom being a "size_zero" skip buried in a counter.

    A quality tier the bot is willing to copy must be a tier it can actually size.
    """
    print("\n[16] Every tier the bot will copy must produce a tradeable size")
    rm = RiskManager(await fresh_db(balance=100.0))

    # The sizing tiers in calculate_position_size, by the score that lands in each.
    tiers = {"elite": 95, "good": 85, "ok": 75, "scout": 66}
    # A realistic book as positions open against it.
    for bal in (89.74, 80.0, 70.0):
        for name, score in tiers.items():
            size = rm.calculate_position_size(trust_score=score, current_balance=bal)
            check(f"{name} tier is tradeable at a ${bal:.0f} book", size > 0,
                  f"${size:.2f}" if size else "BLOCKED by MIN_POSITION_SIZE_USD")

    # Below that the book is in real drawdown and tiers DO start dropping out. That is
    # intended, but it must degrade in quality order — the thinnest-evidence tier stands
    # down first and the proven ones keep trading — never all at once.
    deep = {n: rm.calculate_position_size(trust_score=sc, current_balance=45.0)
            for n, sc in tiers.items()}
    print(f"      at a $45 book (50% drawdown): "
          + "  ".join(f"{n}={'$%.2f' % v if v else 'stood down'}" for n, v in deep.items()))
    check("in a deep drawdown the proven tiers keep trading", deep["elite"] > 0,
          f"${deep['elite']:.2f}")
    check("and sizing degrades in quality order",
          deep["elite"] >= deep["good"] >= deep["ok"] >= deep["scout"],
          " >= ".join(f"{v:.2f}" for v in deep.values()))

    # Risk discipline must survive the larger cap: the whole point of the ceiling.
    worst = rm.calculate_position_size(trust_score=100, current_balance=100.0,
                                       conviction=1.5)
    check("a single position still cannot exceed the dollar ceiling",
          worst <= settings.MAX_POSITION_SIZE_USD, f"${worst:.2f}")
    check("a single position stays within the book percentage",
          worst <= 100.0 * settings.MAX_POSITION_SIZE_PCT / 100 * 1.5 + 0.01,
          f"${worst:.2f}")
    heat = settings.MAX_RISK_PER_TRADE_PCT * settings.MAX_OPEN_POSITIONS
    check("total portfolio heat stays sane", heat <= 15.0,
          f"{heat:.0f}% if every open position stopped out at once")


async def test_open_socket_is_not_proof_of_a_working_feed():
    """
    REGRESSION, measured on the live FOMO feed 2026-10-03.

    The free plan reports realtime=False and holds a ~7,000 event buffer. A connection
    can spend its time replaying that backlog: of 42 buy frames observed, 40 were
    replay=True with a median age of 1,128s against MAX_SIGNAL_AGE_SECONDS=900.

    The bot treated "socket open" as "feed healthy", which throttled the REST safety net
    to one poll every 2 hours while every frame the socket delivered was discarded as
    stale. REST does return fresh data (freshest observed: 3s), so the fallback has to
    key off whether actionable alerts are actually arriving.
    """
    print("\n[17] A websocket replaying stale backlog must not suppress REST polling")
    from core.auto_trader import AutoTrader
    import time as _t

    at = AutoTrader(db=None, market_data=None, token_checker=None,
                    risk_manager=None, paper_trader=None)

    check("a closed socket is never a working feed", not at._ws_delivering_fresh())

    # Just connected: trusted without proof, so the normal post-connect replay burst
    # does not trigger paid REST polls.
    at._ws_connected = True
    at._ws_connected_at = _t.monotonic()
    at._ws_last_fresh = 0.0
    check("a just-connected socket gets a grace period", at._ws_delivering_fresh())

    # Grace expired with nothing actionable delivered: this is the stale-replay case.
    at._ws_connected_at = _t.monotonic() - (settings.WS_FRESH_GRACE_SECONDS + 60)
    check("a socket delivering only STALE frames is not a working feed",
          not at._ws_delivering_fresh(),
          "REST polling must take over")

    # One genuinely fresh alert is the proof that matters.
    at._ws_last_fresh = _t.monotonic()
    check("one actionable alert makes it a working feed again",
          at._ws_delivering_fresh())

    # And that proof expires.
    at._ws_last_fresh = _t.monotonic() - (settings.WS_FRESH_TIMEOUT_SECONDS + 60)
    check("stale proof expires", not at._ws_delivering_fresh())

    check("the grace period is shorter than the proof timeout",
          settings.WS_FRESH_GRACE_SECONDS < settings.WS_FRESH_TIMEOUT_SECONDS,
          f"{settings.WS_FRESH_GRACE_SECONDS}s < {settings.WS_FRESH_TIMEOUT_SECONDS}s")


async def test_one_missing_source_must_not_block_every_entry():
    """
    THE REGRESSION THAT COST FOUR DEPLOYS.

    The live funnel finally showed it: 20 signals reached the copy step, passed the
    trader, freshness, chain and sizing gates, and all 20 died on "no_reliable_price".

    require_consensus=True returned None whenever only ONE source could price a token,
    so "the sources disagree" (bad data) and "only one source answered" (a rate-limited
    upstream) were handled identically. On a shared host DexScreener rate-limits hard,
    and that single conflation blocked 100% of entries while every other gate looked
    healthy.

    Jupiter alone is sufficient to OPEN: usdPrice comes back directly so the decimals
    class of bug cannot occur, it carries real pool liquidity, and it is the venue we
    execute through. DexScreener alone is not - that is the source whose bad-pair bug
    produced a 16,000x error.
    """
    print("\n[18] A rate-limited second source must not block every entry")
    from core.market_data import MarketData
    md = MarketData()

    J = {"price_usd": 1.0, "source": "jupiter", "decimals": 6, "liquidity_usd": 400_000.0}
    D = {"price_usd": 1.02, "source": "dexscreener", "symbol": "T",
         "liquidity_usd": 500_000.0}
    D_1000X = dict(D, price_usd=0.001)

    agreed = md._merge("MINT", J, D, require_consensus=True)
    check("two agreeing sources still open a position",
          agreed is not None and agreed["confidence"] == "high")

    check("a 1000x disagreement is STILL refused",
          md._merge("MINT", J, D_1000X, require_consensus=True) is None,
          "the decimals-bug guard must survive this change")

    jup_only = md._merge("MINT", J, None, require_consensus=True)
    check("JUPITER ALONE can open a position", jup_only is not None,
          "this is the case that blocked every live trade")
    check("...and it carries real liquidity, so the safety gate can run",
          jup_only and jup_only.get("liquidity_usd") == 400_000.0)
    check("...marked medium confidence, not high",
          jup_only and jup_only["confidence"] == "medium")

    check("DEXSCREENER ALONE still cannot open a position",
          md._merge("MINT", None, D, require_consensus=True) is None,
          "the 16,000x bad-pair source is not trusted on its own")
    monitor = md._merge("MINT", None, D, require_consensus=False)
    check("...but it CAN still price an open position for stop-loss",
          monitor is not None and monitor["price_usd"] > 0,
          "refusing to price an open position means refusing to stop-loss it")

    check("no source at all is still refused",
          md._merge("MINT", None, None, require_consensus=True) is None)

    check("source health is counted for diagnosis",
          md.source_stats.get("jupiter_only", 0) > 0
          and md.source_stats.get("dexscreener_only", 0) > 0,
          str(md.source_stats))


async def test_price_survives_a_throttled_jupiter_price_api():
    """
    The live counters showed Jupiter answering ZERO times out of seven on Render:

        Price sources:
          both agreed: 0   jupiter only: 0
          dexscreener only: 1   neither: 6

    Letting Jupiter open a position alone is useless when Jupiter never answers. The
    price path tried a single host (lite-api, the one that rate-limits hardest from a
    datacenter IP) while the SWAP path already tried two, so execution had a fallback
    and pricing did not.

    Last resort is a swap QUOTE - the price we would actually trade at, reached through
    the swap hosts. If a quote cannot be had the trade could not execute anyway, so this
    never claims a price we could not trade at.
    """
    print("\n[19] A throttled Jupiter price API must not stop us pricing a token")
    from core.market_data import MarketData, JUP_PRICE_URLS

    check("the price path has a second host", len(JUP_PRICE_URLS) >= 2,
          str(JUP_PRICE_URLS))

    md = MarketData()

    class FakeTrader:
        """Quotes 1 token per USDC, with a configurable price impact."""
        def __init__(self, impact):
            self.impact = impact
        async def get_mint_decimals(self, mint):
            return 6
        async def _get_quote(self, inp, out, amount_raw, slippage):
            return {"outAmount": str(amount_raw), "priceImpactPct": str(self.impact)}

    # A deep pool: a $100 probe barely moves it.
    md.solana_trader = FakeTrader(0.0002)
    deep = await md._jupiter_quote_price("MINT_DEEP")
    check("a quote prices the token when the price API is down", deep is not None)
    check("...at the executable price", deep and abs(deep["price_usd"] - 1.0) < 1e-9,
          f"{deep['price_usd'] if deep else '?'}")
    check("...and it is trusted like Jupiter, because it IS Jupiter",
          deep and deep["source"] == "jupiter")
    check("...with depth measured from price impact",
          deep and deep["liquidity_usd"] >= settings.MIN_LIQUIDITY_USD,
          f"${deep['liquidity_usd']:,.0f}" if deep else "?")

    # Zero impact means deeper than the probe can measure, NOT empty. Reading it the
    # naive way blocked the deepest pools on the market while passing thinner ones.
    md.solana_trader = FakeTrader(0.0)
    deepest = await md._jupiter_quote_price("MINT_DEEPEST")
    check("zero price impact reads as very deep, not as empty",
          deepest and deepest["liquidity_usd"] >= settings.MIN_LIQUIDITY_USD,
          f"${deepest['liquidity_usd']:,.0f}" if deepest else "BLOCKED")

    # A thin pool must still be refused - this is the whole point of the gate.
    md.solana_trader = FakeTrader(0.05)        # 5% impact on $100 -> ~$2k of depth
    thin = await md._jupiter_quote_price("MINT_THIN")
    check("a THIN pool is still refused by the liquidity gate",
          thin and thin["liquidity_usd"] < settings.MIN_LIQUIDITY_USD,
          f"${thin['liquidity_usd']:,.0f}" if thin else "?")

    # No quote at all means no price: we never guess.
    class DeadTrader:
        async def get_mint_decimals(self, mint):
            return 6
        async def _get_quote(self, *a, **k):
            return None
    md.solana_trader = DeadTrader()
    check("no quote means no price", await md._jupiter_quote_price("MINT_X") is None)

    md.solana_trader = None
    check("and with no trader wired in it degrades quietly",
          await md._jupiter_quote_price("MINT_X") is None)


async def test_market_data_surface_is_intact():
    """
    A patch that replaced a slice of market_data.py between two anchors silently DELETED
    _dexscreener_pairs, which sat between them. Every DexScreener price call then raised
    AttributeError, get_token_price propagated it, and _copy_trade's catch-all swallowed
    it — so 47 consecutive signals were lost with no skip reason, no price-source counts,
    and no trade. The code imported and compiled perfectly.

    Compiling is not the same as being whole. This asserts the methods the trading path
    depends on actually exist, and that pricing does not raise.
    """
    print("\n[20] market_data must still have every method the trading path calls")
    from core.market_data import MarketData

    required = [
        "get_token_price", "get_sol_price_usd", "get_token_info",
        "_jupiter_price", "_jupiter_quote_price",
        "_dexscreener_price", "_dexscreener_pairs", "_merge", "_get_session",
    ]
    missing = [m for m in required if not hasattr(MarketData, m)]
    check("every method the trading path calls exists", not missing,
          f"MISSING: {missing}" if missing else "all present")

    # The failure was a raise, not a None, and a raise is what hid it. Pricing must
    # degrade to None rather than throw, whatever the upstreams do.
    md = MarketData()
    class DeadSession:
        closed = False
        def get(self, *a, **k):
            raise RuntimeError("upstream down")
        async def close(self):
            pass
    md.session = DeadSession()
    try:
        out = await md.get_token_price("SOME_MINT", "solana", require_consensus=True,
                                       use_cache=False)
        raised = None
    except Exception as e:
        out, raised = None, e
    check("a dead upstream returns None instead of raising", raised is None,
          f"raised {type(raised).__name__}: {raised}" if raised else "returned cleanly")
    check("...and that result is simply no price", out is None)


async def test_an_rpc_error_body_must_not_end_the_failover():
    """
    REGRESSION from a live refusal: "Could not read USDC balance (all RPCs failed) —
    refusing to size a trade against an unknown balance". The refusal was right and the
    $7.59 was returned, but the read should never have failed.

    Measured against the live wallet on 2026-10-03:
        api.mainnet-beta.solana.com   USDC $77.60
        solana-rpc.publicnode.com     JSON-RPC error -32602 (no mint filter support)
        api.mainnet.solana.com        USDC $77.60

    _rpc returned on the first HTTP 200 regardless of the body, so once endpoint #1 was
    in its 429 cooldown, #2's error body ended the chain and #3 — which answers
    correctly — was never tried. The error was then written to the read cache.

    An HTTP 200 carrying a JSON-RPC error is a failed call.
    """
    print("\n[21] A JSON-RPC error body must fail over, not end the chain")
    from core.solana_trader import SolanaLiveTrader

    st = SolanaLiveTrader()
    calls = []

    class FakeResp:
        def __init__(self, payload):
            self.status = 200
            self._p = payload
        async def json(self):
            return self._p
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class FakeSession:
        closed = False
        def post(self, url, **kw):
            calls.append(url)
            # The middle endpoint answers 200 with an error body.
            if "publicnode" in url or len(calls) == 1:
                return FakeResp({"error": {"code": -32602, "message": "unsupported"}})
            return FakeResp({"result": {"value": 42}})

    st._session = FakeSession()
    st.rpc_urls = ["https://broken-one.example", "https://publicnode.example",
                   "https://good.example"]
    st._read_cache.clear()

    out = await st._rpc("getTokenAccountsByOwner", ["x"])
    check("the failover continues past an error body",
          len(calls) == 3, f"tried {len(calls)} endpoint(s): {calls}")
    check("...and returns the GOOD endpoint's result",
          isinstance(out, dict) and out.get("result", {}).get("value") == 42,
          str(out)[:70])
    check("an error response is never cached",
          not any("error" in str(v[1]) for v in st._read_cache.values()),
          f"cache={ {k: v[1] for k, v in st._read_cache.items()} }")

    # When EVERY endpoint errors, the caller still sees the error - but as a failure,
    # never as a zero balance. A false zero is what wiped the book once before.
    calls.clear()
    st._read_cache.clear()
    class AllBad(FakeSession):
        def post(self, url, **kw):
            calls.append(url)
            return FakeResp({"error": {"code": -32602, "message": "unsupported"}})
    st._session = AllBad()
    out2 = await st._rpc("getTokenAccountsByOwner", ["x"])
    check("every endpoint is tried before giving up", len(calls) == 3, str(len(calls)))
    check("the error is surfaced, not swallowed as success",
          isinstance(out2, dict) and out2.get("error") is not None, str(out2)[:60])
    check("and nothing was cached", not st._read_cache)


async def test_all_rpcs_cooling_must_not_mean_going_blind():
    """
    REGRESSION from two live buys lost in one evening, both to:
    "Could not read USDC balance (all RPCs failed) - refusing to size a trade against an
    unknown balance".

    Refusing to spend against an unknown balance is correct and stays. The fault was
    giving up without trying: when every endpoint sat inside its 429 cooldown, _rpc
    returned None having sent no request at all. Three public endpoints on one shared
    Render IP get throttled together, so the bot went deliberately blind for up to 30s
    and threw away whatever signal arrived in that window.

    A nearly-expired 429 is still worth one attempt: the worst case is another 429, which
    is the state we are already in.
    """
    print("\n[22] Every RPC cooling down must not mean sending nothing")
    from core.solana_trader import SolanaLiveTrader
    import time as _t

    st = SolanaLiveTrader()
    sent = []

    class FakeResp:
        status = 200
        async def json(self): return {"result": {"value": 7}}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class FakeSession:
        closed = False
        def post(self, url, **kw):
            sent.append(url)
            return FakeResp()

    st._session = FakeSession()
    st.rpc_urls = ["https://a.example", "https://b.example", "https://c.example"]

    # Every endpoint cooling, with c expiring soonest.
    now = _t.monotonic()
    st._rpc_cooldown = {"https://a.example": now + 300,
                        "https://b.example": now + 200,
                        "https://c.example": now + 100}
    st._read_cache.clear()

    out = await st._rpc("getBalance", ["w"])
    check("a request is still sent when everything is cooling", len(sent) >= 1,
          f"sent {len(sent)}")
    check("...to the endpoint whose cooldown expires soonest",
          sent and sent[0] == "https://c.example", sent[0] if sent else "none")
    check("...and the read succeeds instead of returning None",
          isinstance(out, dict) and out.get("result", {}).get("value") == 7, str(out)[:50])

    # Normal operation must be unchanged: a healthy endpoint is used, cooling ones skipped.
    sent.clear()
    st._read_cache.clear()
    st._rpc_cooldown = {"https://a.example": now + 300}
    out2 = await st._rpc("getBalance", ["w2"])
    check("a cooling endpoint is still skipped when a healthy one exists",
          sent and sent[0] == "https://b.example", sent[0] if sent else "none")
    check("and that read succeeds too", isinstance(out2, dict))


async def test_a_banked_position_that_stalls_frees_its_slot():
    """
    With only MAX_OPEN_POSITIONS slots, a winner that has stopped moving is not free to
    hold: every signal arriving while the slots are full is a trade not taken.

    Once TP_STALE_AFTER_TIER has banked, the downside is already protected by that tier's
    locked stop, so little is defended by waiting and a real opportunity cost is paid. The
    clock runs from the LAST TIER BANKED, not from when the position opened — a position
    still climbing through tiers is working and must never be cut.
    """
    print("\n[23] A banked position that stalls must free its slot")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    await open_test_position(db, engine, md, size=10.0, entry=1.0)
    entry = float((await db.get_open_trades())[0]["entry_price"])

    tier = settings.TP_STALE_AFTER_TIER
    trigger = settings.TP_LADDER[tier - 1][0]

    # Climb to the tier that arms the rule.
    md.price = entry * (1 + (trigger + 2) / 100)
    await engine.check_and_close_positions()
    t = (await db.get_open_trades())[0]
    check(f"reached TP{tier}", t["is_scaled_out"] == tier, f"stage={t['is_scaled_out']}")

    # Still fresh: it must be left alone.
    closed = await engine.check_and_close_positions()
    check("a freshly banked position is NOT cut", len(closed) == 0,
          closed[0]["status"] if closed else "held")

    # Age the last tier past the limit.
    old = (datetime.now(timezone.utc)
           - timedelta(hours=settings.TP_STALE_HOURS + 0.5)).strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(db.db_path) as conn:
        await conn.execute("UPDATE paper_trades SET last_scale_at = ? WHERE id = ?",
                           (old, t["id"]))
        await conn.commit()

    closed = await engine.check_and_close_positions()
    check(f"after {settings.TP_STALE_HOURS:.0f}h idle it closes",
          len(closed) == 1 and closed[0]["status"] == "CLOSED_STALE",
          closed[0]["status"] if closed else "still open")
    check("the slot is free again", len(await db.get_open_trades()) == 0)

    p = await db.get_portfolio()
    check("and it closed in profit, not as a loss", p["current_balance"] > 100.0,
          f"${p['current_balance']:.2f}")

    # A position that has NOT reached the arming tier must never be cut by this rule,
    # however long it has been open — that is what POSITION_TIMEOUT_HOURS is for.
    db2 = await fresh_db(balance=100.0)
    md2 = FakeMarketData()
    eng2 = TradeEngine(db2, md2)
    await open_test_position(db2, eng2, md2, size=10.0, entry=1.0)
    e2 = float((await db2.get_open_trades())[0]["entry_price"])
    md2.price = e2 * 1.02                      # barely up, no tier banked
    async with aiosqlite.connect(db2.db_path) as conn:
        await conn.execute("UPDATE paper_trades SET last_scale_at = ? WHERE id = 1", (old,))
        await conn.commit()
    closed = await eng2.check_and_close_positions()
    check("a position below the arming tier is untouched by the stale rule",
          len(closed) == 0, closed[0]["status"] if closed else "held")


async def test_position_turnover_keeps_slots_available():
    """
    Capacity is MAX_OPEN_POSITIONS x (24 / max hold hours), and it was the binding
    constraint on the whole bot:

        48h hold ->  2.5 trades/day   against a feed offering ~48 copyable buys/day
        12h hold -> 10.0 trades/day

    At 48h every slot was occupied by something that had stopped doing anything, and ~45
    signals a day were refused for want of a slot. The TP ladder's stale rule arms at TP3,
    which only 15.8% of trades reach, so it could not fix this alone.

    This asserts the timeout actually fires and frees the slot — in profit or at a loss,
    because an unmoving position costs the same either way.
    """
    print("\n[24] A position must not hold a slot indefinitely")
    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    await open_test_position(db, engine, md, size=10.0, entry=1.0)
    entry = float((await db.get_open_trades())[0]["entry_price"])

    # Up a little, nowhere near any tier: exactly the case that used to squat for 2 days.
    md.price = entry * 1.05
    closed = await engine.check_and_close_positions()
    check("a fresh position is left alone", len(closed) == 0,
          closed[0]["status"] if closed else "held")

    old = (datetime.now(timezone.utc)
           - timedelta(hours=settings.POSITION_TIMEOUT_HOURS + 1)).strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(db.db_path) as conn:
        await conn.execute("UPDATE paper_trades SET opened_at = ? WHERE id = 1", (old,))
        await conn.commit()

    closed = await engine.check_and_close_positions()
    check(f"past {settings.POSITION_TIMEOUT_HOURS:.0f}h it closes and frees the slot",
          len(closed) == 1 and closed[0]["status"] == "CLOSED_TIMEOUT",
          closed[0]["status"] if closed else "still open")
    check("the slot is available again", len(await db.get_open_trades()) == 0)

    cap = settings.MAX_OPEN_POSITIONS * (24.0 / settings.POSITION_TIMEOUT_HOURS)
    check("turnover supports a useful number of trades per day", cap >= 8.0,
          f"{cap:.1f} trades/day at {settings.POSITION_TIMEOUT_HOURS:.0f}h hold "
          f"x {settings.MAX_OPEN_POSITIONS} slots")
    check("the stale rule still arms before the global timeout",
          settings.TP_STALE_HOURS < settings.POSITION_TIMEOUT_HOURS,
          f"stale {settings.TP_STALE_HOURS:.0f}h < timeout "
          f"{settings.POSITION_TIMEOUT_HOURS:.0f}h")


async def test_a_throttled_quote_is_not_an_unroutable_token():
    """
    REGRESSION: the bot reported "No Jupiter route / liquidity for this pair" for HOOKED,
    a token that at that moment had 3 routes and $844k of liquidity. The message was wrong.

    _get_quote returned None for two unrelated situations and the caller reported both the
    same way:
        * the pair genuinely cannot be routed        -> give up, the token is untradeable
        * every host was throttled or unreachable    -> RETRY, the token is fine

    and the real reason was logged at DEBUG, below the production log level. Same fault as
    the Jupiter price path, the _copy_trade exception and the swap builder: a failure that
    did not name itself, so a throttle looked like a dead token.
    """
    print("\n[25] A throttled quote must not be reported as an unroutable token")
    from core.solana_trader import SolanaLiveTrader
    st = SolanaLiveTrader()

    class Resp:
        def __init__(self, status, body):
            self.status, self._b = status, body
        async def text(self): return self._b
        async def json(self): return {}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    def session_returning(status, body):
        class S:
            closed = False
            def get(self, *a, **k): return Resp(status, body)
        return S()

    # Every host rate limited -> transport, worth retrying.
    st._session = session_returning(429, "rate limited")
    await st._get_quote("A", "B", 1_000_000, 250)
    check("a 429 from every host reads as TRANSPORT, not as no-route",
          st._last_quote_was_transport is True, str(st._last_quote_error))

    # Jupiter's routing verdict arrives as HTTP 400 with an errorCode. That is a real
    # answer — retrying a token Jupiter says is untradable just wastes the signal.
    st._session = session_returning(
        400, '{"error":"The token X is not tradable","errorCode":"TOKEN_NOT_TRADABLE"}')
    await st._get_quote("A", "B", 1_000_000, 250)
    check("TOKEN_NOT_TRADABLE reads as a genuine no-route",
          st._last_quote_was_transport is False, str(st._last_quote_error))

    st._session = session_returning(
        400, '{"errorCode":"COULD_NOT_FIND_ANY_ROUTE"}')
    await st._get_quote("A", "B", 1_000_000, 250)
    check("COULD_NOT_FIND_ANY_ROUTE reads as a genuine no-route",
          st._last_quote_was_transport is False, str(st._last_quote_error))

    # A 500 is the infrastructure failing, not a verdict about the token.
    st._session = session_returning(500, "internal error")
    await st._get_quote("A", "B", 1_000_000, 250)
    check("a 5xx reads as TRANSPORT", st._last_quote_was_transport is True,
          str(st._last_quote_error))

    check("the failure reason is always recorded",
          bool(st._last_quote_error), "must never be empty after a failure")


async def test_tp1_then_stop_must_not_lose_money():
    """
    Operator's objection, and a correct one: if TP1 banks a slice and the stop then moves
    to "breakeven", a position that falls back and stops out could still finish NEGATIVE
    once costs are paid.

    Measured on real Jupiter quotes: slippage 0.25%/side, gas $0.0036/tx, and a $0.179
    REFUNDABLE token-account rent per new mint. The rent dominates — 3.6% of a $5 position,
    far larger than slippage or gas.

        stop at entry (+0%)  -> +2.1% of position
        stop at +2%          -> +3.7%

    A stop at exactly entry is not breakeven: the remainder still pays exit slippage and
    gas, and the entry slippage is already sunk. The first tier therefore locks at +2%,
    enough for the remainder to cover its own exit.
    """
    print("\n[26] TP1 then a stop-out must still be profitable")
    first_trigger, first_bank, first_lock = settings.TP_LADDER[0]

    check("the first tier's stop sits ABOVE entry, not at it", first_lock > 0,
          f"+{first_lock:.1f}% — a stop at entry does not cover exit costs")

    # Round-trip costs measured live; the lock must clear them with room to spare.
    SLIP_PER_SIDE, GAS_USD, SOL_PX = 0.25, 0.0036, 120.0
    round_trip_pct = SLIP_PER_SIDE * 2
    check("...by more than the round-trip slippage it must cover",
          first_lock > round_trip_pct,
          f"+{first_lock:.1f}% vs {round_trip_pct:.2f}% round trip")

    db = await fresh_db(balance=100.0)
    md = FakeMarketData()
    engine = TradeEngine(db, md)
    SIZE = 5.0
    await open_test_position(db, engine, md, size=SIZE, entry=1.0)
    entry = float((await db.get_open_trades())[0]["entry_price"])

    md.price = entry * (1 + (first_trigger + 1) / 100)
    await engine.check_and_close_positions()
    t = (await db.get_open_trades())[0]
    check("TP1 banked", t["is_scaled_out"] == 1, f"stage={t['is_scaled_out']}")

    sl = float(t["stop_loss_price"])
    check("the stop is above the entry price", sl > entry,
          f"SL ${sl:.6f} vs entry ${entry:.6f}")

    # Fall back and stop out.
    md.price = sl * 0.999
    closed = await engine.check_and_close_positions()
    check("it closes on the stop", len(closed) == 1, closed[0]["status"] if closed else "open")

    p = await db.get_portfolio()
    realised = p["current_balance"] - 100.0
    check("the whole round trip finishes in PROFIT, not a loss",
          realised > 0, f"${realised:+.4f} on a ${SIZE:.2f} position")

    # And the refundable rent must be swept promptly, or it eats the edge.
    rent_usd = 1_488_440 / 1e9 * SOL_PX
    stranded = rent_usd * settings.RECLAIM_WHEN_EMPTY_ACCOUNTS
    check("rent is reclaimed before it exceeds a position's worth of value",
          stranded < settings.MAX_POSITION_SIZE_USD,
          f"${stranded:.2f} held across {settings.RECLAIM_WHEN_EMPTY_ACCOUNTS} accounts "
          f"vs ${settings.MAX_POSITION_SIZE_USD:.2f} position")
    check("auto reclaim is on", settings.AUTO_RECLAIM_RENT)


async def main():
    print("=" * 78)
    print("FOMO BOT — INTEGRATION TESTS (PAPER mode, throwaway DB, no network)")
    print("=" * 78)

    for t in (test_position_cap_blocks_all_in, test_risk_gates, test_full_ladder,
              test_ladder_survives_a_price_gap,
              test_trail_does_not_preempt_ladder, test_trail_protects_after_tp1,
              test_stop_loss, test_unreliable_price_protects_but_does_not_profit_take,
              test_no_double_settlement, test_exposure_and_duplicates,
              test_balance_never_negative, test_mirror_whale_sell,
              test_trader_scoring_discriminates,
              test_rpc_outage_cannot_zero_the_book,
              test_phantom_detection_needs_a_real_read,
              test_scout_score_respects_sample_size,
              test_every_quality_tier_can_actually_trade,
              test_open_socket_is_not_proof_of_a_working_feed,
              test_one_missing_source_must_not_block_every_entry,
              test_price_survives_a_throttled_jupiter_price_api,
              test_market_data_surface_is_intact,
              test_an_rpc_error_body_must_not_end_the_failover,
              test_all_rpcs_cooling_must_not_mean_going_blind,
              test_a_banked_position_that_stalls_frees_its_slot,
              test_position_turnover_keeps_slots_available,
              test_a_throttled_quote_is_not_an_unroutable_token,
              test_tp1_then_stop_must_not_lose_money):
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
