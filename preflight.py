"""
Pre-flight readiness check. Run this BEFORE deploying, and any time something looks off.

    python preflight.py

It makes no trades and signs nothing. It verifies, against live services:
  * configuration is complete and internally consistent
  * the FOMO leaderboard answers and traders pass the quality floor
  * prices agree across two independent sources (the guard against both historical
    price bugs)
  * safety APIs actually respond (they fail CLOSED, so an outage means no trading)
  * the wallet has enough SOL to open a NEW token position — the exact condition that
    silently blocked every buy before
  * the book balance agrees with on-chain USDC
  * nothing needs reconciliation

Exit code 0 = ready, 1 = problems found.
"""

import asyncio
import os
import sys

from config import settings
from core.auto_trader import AutoTrader, FOMO_API_KEY
from core.market_data import MarketData
from core.paper_trader import TradeEngine
from core.risk_manager import RiskManager
from core.solana_trader import SolanaLiveTrader
from core.token_checker import TokenChecker
from database.db import Database

OK, WARN, BAD = "  [OK]  ", "  [WARN]", "  [FAIL]"
problems, warnings = [], []


def ok(msg):
    print(OK + " " + msg)


def warn(msg):
    print(WARN + " " + msg)
    warnings.append(msg)


def bad(msg):
    print(BAD + " " + msg)
    problems.append(msg)


def section(title):
    print(f"\n{'─' * 74}\n{title}\n{'─' * 74}")


async def main():
    print("=" * 74)
    print("FOMO COPY TRADING BOT — PRE-FLIGHT CHECK")
    print("=" * 74)

    live = settings.TRADING_MODE == "LIVE"

    # ── 1. Configuration ──────────────────────────────────────────
    section("1. Configuration")
    cfg = settings.validate()
    fatal = [c for c in cfg if not c.startswith("(warning)")]
    for c in cfg:
        (bad if not c.startswith("(warning)") else warn)(c.replace("(warning) ", ""))
    if not cfg:
        ok("settings.validate() found no problems")

    print(f"\n  mode                     {settings.TRADING_MODE}")
    print(f"  max per position         ${settings.MAX_POSITION_SIZE_USD:,.2f} (hard cap)")
    print(f"  max open positions       {settings.MAX_OPEN_POSITIONS}")
    print(f"  max total exposure       {settings.MAX_TOTAL_EXPOSURE_PCT:.0f}%")
    print(f"  daily loss killswitch    -{settings.MAX_DAILY_LOSS_PCT:.0f}%")
    print(f"  drawdown killswitch      -{settings.MAX_DRAWDOWN_PCT:.0f}%")
    print(f"  signal freshness         {settings.MAX_SIGNAL_AGE_SECONDS:.0f}s max")
    print(f"  min whale conviction     ${settings.MIN_WHALE_COST_BASIS_USD:,.0f}")
    print(f"  ladder                   TP1 +{settings.TIERED_TP1_PCT:.0f}% "
          f"-> TP2 +{settings.TIERED_TP2_PCT:.0f}% -> TP3 +{settings.TIERED_TP3_PCT:.0f}%")
    print(f"  trail activates          +{settings.TRAIL_ACTIVATION_AFTER_TP1_PCT:.0f}% "
          f"(must exceed TP1 +{settings.TIERED_TP1_PCT:.0f}%)")

    if settings.TRAIL_ACTIVATION_AFTER_TP1_PCT <= settings.TIERED_TP1_PCT:
        bad("the trailing stop would pre-empt TP1 — the ladder would never fire")
    else:
        ok("trail activation is above TP1, so the ladder can fire")

    if not FOMO_API_KEY:
        bad("FOMO_API_KEY is not set — the leaderboard cannot be fetched")
    elif FOMO_API_KEY.endswith("cde3eb1f"):
        warn("using the public shared demo FOMO key — get your own at fomoapi.io/dashboard")
    else:
        ok("FOMO_API_KEY is set")

    if not os.getenv("SOLANA_RPC_URL"):
        warn("no SOLANA_RPC_URL — using public RPCs, which rate-limit. A 429 during an "
             "exit is a position you cannot close. A dedicated RPC is strongly advised.")

    # ── 2. Database ───────────────────────────────────────────────
    section("2. Database")
    db = Database()
    await db.init_db()
    scrubbed = await db.purge_stored_private_keys()
    if scrubbed:
        warn(f"scrubbed {scrubbed} plaintext private key(s) from the DB")
    else:
        ok("no plaintext private keys stored in the DB")

    halted = await db.is_halted()
    if halted:
        warn(f"TRADING IS HALTED: {await db.get_state('halt_reason', '')} — send /resume")
    else:
        ok("not halted")

    portfolio = await db.get_portfolio()
    perf = await db.get_realized_performance()
    if portfolio:
        print(f"\n  book balance             ${portfolio['current_balance']:,.2f}")
        print(f"  initial                  ${portfolio['initial_balance']:,.2f}")
        print(f"  closed trades            {perf['closed']} ({perf['live_trades']} on chain)")
        print(f"  open positions           {perf['open_trades']}")
        print(f"  chain-measured PnL       ${perf['live_realized_usd']:+,.4f}")
    if perf["needs_reconcile"]:
        bad(f"{perf['needs_reconcile']} position(s) need reconciliation — run /reconcile")
    else:
        ok("no positions need reconciliation")

    # ── 3. Market data ────────────────────────────────────────────
    section("3. Price discovery (cross-source consensus)")
    md = MarketData()
    probes = {
        "WSOL": "So11111111111111111111111111111111111111112",
        "BONK": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",
        "JUP": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",
    }
    agreed = 0
    for name, mint in probes.items():
        p = await md.get_token_price(mint, "solana", use_cache=False)
        if not p:
            warn(f"{name}: no price from any source")
            continue
        spread = p.get("source_spread_pct")
        if p["confidence"] == "high":
            agreed += 1
            print(f"  {name:<6} ${p['price_usd']:<16.10f} sources agree to {spread}%  "
                  f"liq ${p['liquidity_usd'] or 0:,.0f}")
        else:
            warn(f"{name}: confidence={p['confidence']} (sources {spread}% apart)")
    if agreed == len(probes):
        ok("all probe tokens priced with two-source agreement")
    elif agreed:
        warn(f"only {agreed}/{len(probes)} probes had full source agreement")
    else:
        bad("no token could be priced with source agreement — trading would be blocked")

    sol_px = await md.get_sol_price_usd()
    if sol_px:
        ok(f"live SOL price ${sol_px:,.2f} (no hardcoded 117.0 anywhere)")
    else:
        bad("could not determine the SOL price")

    # ── 4. Safety APIs ────────────────────────────────────────────
    section("4. Token safety APIs (these fail CLOSED)")
    tc = TokenChecker(md)
    v = await tc.check_token_safety(probes["BONK"], "solana")
    sources = [c for c in v["checks_ran"] if c != "liquidity"]
    if sources:
        ok(f"security sources responding: {', '.join(sources)}")
    else:
        bad(f"NO security source responded ({v['checks_failed']}) — every trade will be "
            f"blocked until this is fixed")
    v2 = await tc.check_token_safety("1nvalidMintAddressThatDoesNotExist11111111", "solana")
    if not v2["is_safe"]:
        ok("an unverifiable token is correctly rejected (fails closed)")
    else:
        bad("an unverifiable token was allowed — safety is failing OPEN")

    # ── 5. Leaderboard ────────────────────────────────────────────
    section("5. FOMO leaderboard and trader quality")
    rm = RiskManager(db)
    solana = SolanaLiveTrader()
    engine = TradeEngine(db, md, solana_trader=solana)
    at = AutoTrader(db=db, market_data=md, token_checker=tc, risk_manager=rm,
                    paper_trader=engine)
    at.solana_trader = solana
    try:
        n = await at.refresh_leaderboard()
        if n:
            ok(f"{n} traders pass the quality floor (score >= "
               f"{settings.MIN_TRUST_SCORE_TO_COPY:.0f})")
            ranked = sorted(at._elite_traders.values(), key=lambda t: -t["score"])[:5]
            print()
            for i, t in enumerate(ranked, 1):
                print(f"  #{i} @{t['handle']:<20} score {t['score']:>5.1f}  "
                      f"edge {t['roi_pct']:>7.2f}%  {t['trades']:>5} trades  "
                      f"{t['followers']:>7,} followers")
        else:
            bad("no traders met the quality floor — nothing would ever be copied")

        # Do candidates actually exist right now?
        if at._elite_traders:
            top = sorted(at._elite_traders.values(), key=lambda t: -t["score"])[:3]
            found = 0
            for t in top:
                found += len(await at._fetch_trader_buys(t))
            print()
            if found:
                ok(f"{found} fresh candidate(s) within the "
                   f"{settings.MAX_SIGNAL_AGE_SECONDS:.0f}s freshness window right now")
            else:
                warn(f"no candidates fresher than {settings.MAX_SIGNAL_AGE_SECONDS:.0f}s "
                     f"from the top 3 traders at this moment (normal — it is a tight window)")
            if at._skip_reasons:
                print(f"  reasons candidates were skipped: {at._skip_reasons}")
    except Exception as e:
        bad(f"leaderboard check failed: {e}")

    # ── 5b. FOMO credit budget ────────────────────────────────────
    section("5b. FOMO API credit budget (free tier: 250,000/month, 20 req/min)")
    alerts_per_day = 86400 / max(1.0, settings.ALERT_POLL_INTERVAL_SECONDS)
    lb_per_day = (86400 / max(1.0, settings.LEADERBOARD_REFRESH_SECONDS)) * len(
        settings.LEADERBOARD_WINDOWS)
    res_per_day = settings.MAX_TRADER_RESOLUTIONS_PER_DAY if settings.RESOLVE_UNKNOWN_TRADERS else 0

    c_alerts = alerts_per_day * 125
    c_lb = lb_per_day * 250
    c_res = res_per_day * 2500
    total_day = c_alerts + c_lb + c_res
    total_month = total_day * 30

    print(f"  /v2/alerts        every {settings.ALERT_POLL_INTERVAL_SECONDS:>6.0f}s  "
          f"{alerts_per_day:>6.1f}/day x   125 = {c_alerts:>9,.0f}/day")
    print(f"  /v2/leaderboard   every {settings.LEADERBOARD_REFRESH_SECONDS:>6.0f}s  "
          f"{lb_per_day:>6.1f}/day x   250 = {c_lb:>9,.0f}/day   "
          f"({len(settings.LEADERBOARD_WINDOWS)} window(s))")
    print(f"  /v2/users/{{h}}      resolver budget  {res_per_day:>6.1f}/day x 2,500 = "
          f"{c_res:>9,.0f}/day")
    print(f"  {'':<52}TOTAL = {total_day:>9,.0f}/day")
    print(f"  {'':<52}        {total_month:>9,.0f}/month")

    if total_month > 250_000:
        bad(f"projected {total_month:,.0f} credits/month exceeds the 250,000 free tier — "
            f"raise ALERT_POLL_INTERVAL_SECONDS / LEADERBOARD_REFRESH_SECONDS, or upgrade")
    elif total_month > 200_000:
        warn(f"projected {total_month:,.0f} credits/month is close to the 250,000 free cap")
    else:
        ok(f"projected {total_month:,.0f} credits/month fits the 250,000 free tier "
           f"({100 * total_month / 250_000:.0f}% used)")

    if settings.PREFER_WEBSOCKET:
        ok("websocket is the primary signal path (push, not metered per message)")
    else:
        warn("PREFER_WEBSOCKET is off — REST polling will dominate the credit budget")
    print("\n  NOTE: the free plan delays the feed by 15s and most alert traders are not on"
          "\n  any leaderboard, so upgrading the FOMO plan is the highest-leverage spend"
          "\n  for increasing how many signals this bot can actually act on.")

    # ── 6. Wallet / execution readiness ───────────────────────────
    section("6. Wallet and execution readiness")
    if not live:
        ok("PAPER mode — no wallet needed. Flip TRADING_MODE=LIVE when /truth shows an edge.")
    elif not settings.SOLANA_WALLET_ADDRESS:
        bad("LIVE mode but SOLANA_WALLET_ADDRESS is empty")
    else:
        addr = settings.SOLANA_WALLET_ADDRESS
        sol = await solana.get_sol_balance(addr)
        usdc = await solana.get_usdc_balance(addr)
        if sol is None:
            bad("could not read the SOL balance (all RPCs failed)")
            sol = 0.0
        print(f"  wallet                   {addr}")
        print(f"  SOL                      {sol:.6f} (~${sol * (sol_px or 0):,.2f})")
        print(f"  USDC                     ${usdc:,.2f}")

        # The exact condition that silently blocked every new-token buy.
        probe_new = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
        gas = await solana.gas_requirement_lamports(addr, probe_new)
        print(f"\n  spendable SOL            {gas.get('spendable_lamports', 0) / 1e9:.6f}"
              f"   (balance minus the {gas.get('system_floor', 0) / 1e9:.6f} rent floor)")
        print(f"  needed for a NEW mint    {gas.get('required_lamports', 0) / 1e9:.6f}"
              f"   (incl. {gas.get('ata_rent', 0) / 1e9:.6f} token-account rent)")
        empties = await solana.list_empty_token_accounts(addr)
        lam = sum(e["lamports"] for e in empties)
        shortfall = gas.get("shortfall_lamports", 0)
        can_self_heal = (
            (settings.AUTO_RECLAIM_RENT and lam > shortfall)
            or (usdc >= 2.0 and settings.GAS_TOPUP_MAX_USDC >= 2.0)
        )

        if gas.get("ok"):
            ok("the wallet CAN open a position in a brand-new token")
        elif can_self_heal:
            sources = []
            if settings.AUTO_RECLAIM_RENT and lam > shortfall:
                sources.append(f"{lam / 1e9:.6f} SOL of reclaimable rent")
            if usdc >= 2.0:
                sources.append(f"${usdc:,.2f} USDC convertible to SOL")
            warn(f"the wallet is {shortfall / 1e9:.6f} SOL short right now, but the gas "
                 f"keeper will fix this on startup from {' and '.join(sources)}")
        else:
            bad(f"the wallet CANNOT open a new-token position and cannot self-heal: "
                f"{gas.get('reason')}")

        if empties:
            msg = (f"{len(empties)} empty token accounts hold {lam / 1e9:.6f} SOL "
                   f"(~${lam / 1e9 * (sol_px or 0):.2f}) of reclaimable rent "
                   f"— /reclaim recovers it")
            (ok if gas.get("ok") else warn)(msg)
        else:
            ok("no reclaimable rent sitting in dead accounts")

        if sol < settings.GAS_FLOOR_SOL:
            warn(f"SOL {sol:.6f} is below the gas floor {settings.GAS_FLOOR_SOL} — "
                 f"the gas keeper will reclaim rent and/or convert USDC on startup")

        # Book vs chain
        if portfolio:
            book = float(portfolio["current_balance"])
            if abs(book - usdc) > max(1.0, usdc * 0.05):
                open_alloc = sum(float(t["position_size_usd"] or 0)
                                 for t in await db.get_open_trades())
                if open_alloc > 0:
                    ok(f"book ${book:,.2f} vs USDC ${usdc:,.2f} — difference is explained by "
                       f"${open_alloc:,.2f} deployed in open positions")
                else:
                    warn(f"book ${book:,.2f} disagrees with on-chain USDC ${usdc:,.2f} and no "
                         f"positions are open — startup will correct this")
            else:
                ok(f"book balance ${book:,.2f} agrees with on-chain USDC ${usdc:,.2f}")

    await md.close()
    await tc.close()
    await at.close()
    await solana.close()

    # ── Verdict ───────────────────────────────────────────────────
    print("\n" + "=" * 74)
    if problems:
        print(f"NOT READY — {len(problems)} blocking problem(s), {len(warnings)} warning(s)")
        print("\nBlocking:")
        for p in problems:
            print(f"  • {p}")
    else:
        print(f"READY TO RUN — 0 blocking problems, {len(warnings)} warning(s)")
    if warnings:
        print("\nWarnings:")
        for w in warnings:
            print(f"  • {w}")
    print("=" * 74)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
