"""
FOMO Copy Trading Bot — Elite Trader Copy Engine

Sources candidate trades from the FOMO Family leaderboard (api.fomoapi.io) and copies
them, subject to the full risk gate.

What was wrong before, and why each mattered:

  * NO RISK GATE. `_copy_trade` never called `risk_manager.should_take_trade()`, so the
    daily-loss killswitch, exposure limits and balance checks never ran on the live path.
  * FAKE TRUST SCORES. Trust was assigned from follower-count buckets with a floor of 62,
    while MIN_TRUST_SCORE_TO_COPY is 60 — so the gate mathematically could never reject
    anyone. Scoring is now based on the whale's realized edge (PnL per dollar of volume)
    plus our own measured results with them, and it genuinely rejects.
  * STALE SIGNALS. `/trades` allowed positions up to 24h old and `/positions` had NO age
    limit at all, so a position a whale opened weeks ago could be copied at today's price
    — i.e. buying their exit liquidity. Now bounded by MAX_SIGNAL_AGE_SECONDS.
  * IGNORED CONVICTION. `costBasisUsd` was captured and never used; a $600 whale dust
    test and a $1.6M conviction bet produced identically sized copies.
  * HARDCODED API KEY committed to a public repo.
  * DUPLICATED WORK. `/trades` and `/positions` return byte-identical payloads (verified
    live), so every candidate was evaluated twice, doubling API load and safety-check
    traffic. Now one call with the other as a fallback.
  * UNBOUNDED MEMORY. `_known_trades`, `_traded_tokens` and `_token_recent_buyers` grew
    forever and were never pruned.
"""

import asyncio
import json
import logging
import time
from datetime import datetime, timezone

import aiohttp

from config import settings
from core.market_data import MarketData
from core.risk_manager import RiskManager
from core.token_checker import TokenChecker
from database.db import Database

logger = logging.getLogger(__name__)

FOMO_API = "https://api.fomoapi.io"
FOMO_WS = "wss://api.fomoapi.io/ws/alerts"

# No hardcoded fallback. The old literal was committed to a public GitHub repo; if the
# key is missing we say so loudly rather than silently using a leaked shared key.
FOMO_API_KEY = (settings.FOMO_API_KEY or "").strip()

LEADERBOARD_WINDOWS = settings.LEADERBOARD_WINDOWS or ["24h", "7d"]

SKIP_MINTS = {
    "So11111111111111111111111111111111111111112",   # Wrapped SOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",   # mSOL
    "7dHbWXmci3dT8UFYWYZweBLXgycu7Y3iL6trKn1Y7ARj",  # stSOL
    "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",   # JUP — infra token, not a call
}

MAX_KNOWN_TRADES = 20_000
MAX_TRADED_TOKENS = 5_000


class AutoTrader:
    """Finds elite-trader buys and copies the ones that pass every gate."""

    def __init__(self, db: Database, market_data: MarketData, token_checker: TokenChecker,
                 risk_manager: RiskManager, paper_trader):
        self.db = db
        self.market_data = market_data
        self.token_checker = token_checker
        self.risk_manager = risk_manager
        self.paper_trader = paper_trader
        self.solana_trader = None          # set by main.py; used for gas pre-checks
        self._session = None

        self._elite_traders = {}
        self._known_trades = {}            # key -> first-seen monotonic ts (for pruning)
        self._traded_tokens = {}           # mint -> monotonic ts
        self._token_recent_buyers = {}
        self._scan_count = 0
        self._ws_connected = False
        # An open socket is not a working signal source. The free plan can spend a
        # connection replaying a ~7,000 event backlog whose frames are far older than
        # MAX_SIGNAL_AGE_SECONDS, which looks identical to a healthy feed while being
        # unactionable. Only a recently delivered, actually-fresh alert counts.
        self._ws_last_fresh = 0.0          # monotonic time of the last actionable frame
        self._ws_connected_at = 0.0        # monotonic time the socket came up
        self._ws_fresh_frames = 0
        self._ws_stale_frames = 0
        # Skip counters only record where a signal DIED, so a stage that returns silently
        # is invisible and a top-N display hides the rest. This counts every buy at every
        # stage, which is the only way to see which gate is actually binding.
        self._funnel = {}
        self._copy_exception_alerted = False
        # The free plan allows 20 requests/minute per key. Credits (a monthly budget) and
        # this rate limit are separate constraints; only the former was being respected.
        self._fomo_call_times = []
        self._fomo_lock = asyncio.Lock()
        self._rate_limited_until = 0.0
        self._last_leaderboard_refresh = None
        self._notify_fn = None
        self._scan_offset = 0
        self._skip_reasons = {}            # per-scan, reset each run_scan
        # Cumulative since boot. The per-scan dict is wiped every 60s, which also wiped
        # everything the websocket path recorded between scans — leaving no way to see
        # why a bot that saw hundreds of alerts took no trades.
        self._skip_totals = {}
        self._seen_alerts = {}             # alert id -> first-seen monotonic ts
        self._alert_cursor = None
        self._alert_cursor_ts = None
        self._last_alert_count = 0
        self._last_alert_poll = 0.0
        self._alert_polls = 0
        self._credit_day = None
        self._credits_spent = 0
        self._resolutions_today = 0
        self._resolution_day = None
        self._resolved_cache = {}          # handle -> trader dict or None (unqualified)
        self._handle_sightings = {}        # handle -> qualifying buys seen (resolver priority)
        self._scout_observations = 0       # position closes observed for trader scouting

    def _headers(self):
        return {"Authorization": f"Bearer {FOMO_API_KEY}", "Accept": "application/json"}

    async def _get_session(self):
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver(), ssl=True)
            self._session = aiohttp.ClientSession(connector=connector, headers=self._headers())
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def _fomo_throttle(self) -> None:
        """
        Hold every FOMO REST call under the plan's requests-per-minute cap.

        Without this the scout backfill's 15 rapid pages consumed the entire minute and
        the leaderboard refresh behind it came back 429 — which presents as an empty
        leaderboard, not as an error, so the bot silently loses every trader it is
        allowed to copy.
        """
        async with self._fomo_lock:
            while True:
                now = time.monotonic()
                if now < self._rate_limited_until:
                    await asyncio.sleep(self._rate_limited_until - now)
                    continue
                cutoff = now - 60.0
                self._fomo_call_times = [t for t in self._fomo_call_times if t > cutoff]
                if len(self._fomo_call_times) < settings.FOMO_MAX_REQUESTS_PER_MIN:
                    self._fomo_call_times.append(now)
                    return
                # Wait until the oldest call ages out of the window.
                sleep_for = 60.0 - (now - self._fomo_call_times[0]) + 0.05
                logger.debug("FOMO rate limit: holding %.1fs", sleep_for)
                await asyncio.sleep(max(0.05, sleep_for))

    def _note_rate_limited(self, retry_after: float = 60.0) -> None:
        """Server said 429. Stop sending until the window clears."""
        self._rate_limited_until = time.monotonic() + max(5.0, retry_after)
        logger.warning(
            "FOMO returned 429 (free tier: %d requests/min). Pausing REST calls for %.0fs — "
            "a rate-limited leaderboard looks like an empty one.",
            settings.FOMO_MAX_REQUESTS_PER_MIN, retry_after,
        )

    def _funnel_hit(self, stage: str):
        self._funnel[stage] = self._funnel.get(stage, 0) + 1

    def _note_skip(self, reason: str):
        self._skip_reasons[reason] = self._skip_reasons.get(reason, 0) + 1
        self._skip_totals[reason] = self._skip_totals.get(reason, 0) + 1

    # ──────────────────────────────────────────────
    #  Trader quality scoring
    # ──────────────────────────────────────────────

    @staticmethod
    def _score_trader(pnl_usd: float, volume_usd: float, trades: int, followers: int) -> float:
        """
        Honest 0–100 quality score for a leaderboard trader.

        The signal that actually matters is EDGE PER DOLLAR TRADED (pnl / volume), not
        absolute PnL — a trader up $431k on $17.6M of volume (2.4% edge) is a very
        different proposition from one up $776k on $1.09M (71% edge). Sample size and
        follower count are secondary.

        Unlike the old follower-bucket version, this genuinely returns sub-60 scores and
        therefore genuinely rejects traders.
        """
        if pnl_usd <= 0 or trades < 5:
            return 0.0

        roi = pnl_usd / max(volume_usd, 1.0)          # realized edge per dollar of volume

        # Edge component (0–60). 0% edge -> 0; 10% edge -> ~48; 20%+ -> 60.
        edge = max(0.0, min(60.0, roi * 300.0))

        # Sample-size confidence (0–25). 5 trades -> ~6, 50 -> ~18, 200+ -> 25.
        sample = min(25.0, 25.0 * (min(trades, 250) / 250.0) ** 0.5)

        # Social corroboration (0–15), heavily diminishing.
        social = min(15.0, 15.0 * (min(followers, 50_000) / 50_000.0) ** 0.4)

        score = edge + sample + social

        # An implausible edge on tiny volume is usually a single lucky moonshot, not
        # skill. Damp it rather than rewarding it.
        if roi > 0.5 and volume_usd < 50_000:
            score *= 0.7

        return round(min(100.0, score), 1)

    # ──────────────────────────────────────────────
    #  Leaderboard
    # ──────────────────────────────────────────────

    async def refresh_leaderboard(self) -> int:
        if not FOMO_API_KEY:
            logger.error(
                "FOMO_API_KEY is not set. Add it to your environment — the previously "
                "hardcoded key was committed to a public repo and must not be used."
            )
            return 0

        logger.info("Fetching FOMO leaderboard...")
        session = await self._get_session()
        all_traders = {}

        for window in LEADERBOARD_WINDOWS:
            try:
                url = f"{FOMO_API}/v2/leaderboard/{window}"
                await self._fomo_throttle()
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status == 429:
                        self._note_rate_limited()
                        continue
                    if resp.status != 200:
                        logger.warning("Leaderboard %s: HTTP %d — %s", window, resp.status,
                                       (await resp.text())[:160])
                        continue
                    data = await resp.json()

                await self._spend_credits(250, f"leaderboard/{window}")
                traders = data.get("traders")
                if not isinstance(traders, list):
                    logger.warning("Leaderboard %s: unexpected payload shape", window)
                    continue

                for t in traders:
                    handle = t.get("handle") or ""
                    if not handle:
                        continue
                    pnl = float(t.get("pnlUsd") or t.get("pnl") or 0)
                    volume = float(t.get("volumeUsd") or t.get("volume") or 0)
                    trades_n = int(t.get("trades") or 0)
                    followers = int(t.get("followers") or 0)

                    score = self._score_trader(pnl, volume, trades_n, followers)
                    if score < settings.MIN_TRUST_SCORE_TO_COPY:
                        continue

                    wallets = t.get("wallets") if isinstance(t.get("wallets"), dict) else {}
                    existing = all_traders.get(handle)
                    if existing:
                        # Prefer the record with the most PROOF behind it, not the one
                        # that flatters the trader. Keeping the highest score meant a
                        # lucky 24h run outranked a proven all-time record, which is
                        # backwards: we are copying people because they keep winning,
                        # not because they won yesterday.
                        proof_new = settings.LEADERBOARD_WINDOW_PROOF.get(window, 0)
                        proof_old = settings.LEADERBOARD_WINDOW_PROOF.get(
                            existing.get("window", ""), 0)
                        if proof_old > proof_new:
                            continue
                        if proof_old == proof_new and existing["score"] >= score:
                            continue

                    all_traders[handle] = {
                        "handle": handle,
                        "display_name": t.get("displayName") or handle,
                        "pnl": pnl,
                        "volume": volume,
                        "trades": trades_n,
                        "followers": followers,
                        "score": score,
                        "roi_pct": (pnl / max(volume, 1.0)) * 100,
                        "window": window,
                        "sol_wallet": wallets.get("solana", ""),
                        "evm_wallet": wallets.get("evm", ""),
                        "verified": bool(wallets.get("verified")),
                    }

                await asyncio.sleep(0.4)
            except Exception as e:
                logger.error("Leaderboard %s error: %s", window, e)

        if not all_traders:
            logger.warning("Leaderboard returned no traders meeting the quality floor "
                           "(min score %.0f)", settings.MIN_TRUST_SCORE_TO_COPY)
            return 0

        self._elite_traders = all_traders
        self._last_leaderboard_refresh = datetime.now(timezone.utc)

        ranked = sorted(all_traders.values(), key=lambda t: -t["score"])
        logger.info("Tracking %d elite traders (quality score >= %.0f). Top 5:",
                    len(ranked), settings.MIN_TRUST_SCORE_TO_COPY)
        for i, t in enumerate(ranked[:5], 1):
            logger.info("  #%d @%-18s score %.1f | PnL $%-12.0f | edge %.2f%% | %d trades | %d followers",
                        i, t["handle"], t["score"], t["pnl"], t["roi_pct"], t["trades"], t["followers"])
        return len(all_traders)

    # ──────────────────────────────────────────────
    #  Scan
    # ──────────────────────────────────────────────

    async def run_scan(self) -> list[dict]:
        self._scan_count += 1
        actions = []
        self._skip_reasons = {}

        try:
            now = datetime.now(timezone.utc)
            if (self._last_leaderboard_refresh is None or
                    (now - self._last_leaderboard_refresh).total_seconds()
                    > settings.LEADERBOARD_REFRESH_SECONDS):
                await self.refresh_leaderboard()

            self._prune_memory()

            candidates = []
            if settings.USE_ALERT_FEED:
                # Sells are mirrored inside process_alerts BEFORE any halt or
                # position-count gate: closing a position must never be blocked.
                candidates, exits = await self.process_alerts()
                self._last_alert_count = len(candidates)
                for ex in exits:
                    actions.append({
                        "action": "WHALE_EXIT_MIRRORED",
                        "trade_id": ex.get("trade_id"),
                        "token_symbol": ex.get("token_symbol"),
                        "pnl_usd": ex.get("total_pnl_usd", ex.get("pnl_usd", 0)),
                        "pnl_pct": ex.get("pnl_pct", 0),
                        "details": f"Mirrored @{ex.get('mirrored_from')}'s exit",
                    })

            # ---- From here on we are opening positions, so the gates apply ----
            if await self.db.is_halted():
                reason = await self.db.get_state("halt_reason", "")
                if candidates:
                    logger.info("Scan #%d: %d candidate(s) ignored — trading halted (%s)",
                                self._scan_count, len(candidates), reason)
                return actions

            portfolio = await self.db.get_portfolio()
            if not portfolio:
                return actions

            open_trades = await self.db.get_open_trades()
            active = [t for t in open_trades if not t.get("needs_reconcile")]
            if len(active) >= settings.MAX_OPEN_POSITIONS:
                logger.debug("Scan #%d: at max positions (%d)", self._scan_count, len(active))
                return actions

            held_tokens = {t["token_address"] for t in open_trades}

            if not self._elite_traders:
                return actions

            # Supplementary source: poll a rotating batch of traders' open positions.
            # Measured as far less useful than the alert feed (of 1,391 sampled open
            # positions, zero were under an hour old), so it is off unless the alert feed
            # is disabled or returned nothing.
            if not settings.USE_ALERT_FEED:
                ranked = sorted(self._elite_traders.values(), key=lambda t: -t["score"])
                batch = settings.TRADER_BATCH_SIZE
                if ranked:
                    start = self._scan_offset % len(ranked)
                    targets = (ranked + ranked)[start:start + batch]
                    self._scan_offset = (start + batch) % len(ranked)
                    for trader in targets:
                        try:
                            candidates.extend(await self._fetch_trader_buys(trader))
                            await asyncio.sleep(0.3)
                        except Exception as e:
                            logger.error("Error fetching @%s: %s", trader["handle"], e)

            if not candidates:
                logger.debug("Scan #%d: no fresh candidates", self._scan_count)
                if self._skip_reasons:
                    logger.debug("Scan #%d skips: %s", self._scan_count, self._skip_reasons)
                return actions

            # Best first: strongest trader x strongest conviction
            candidates.sort(key=lambda c: -(c["trader_score"] * c.get("conviction", 1.0)))
            logger.info("Scan #%d: %d fresh candidate(s) to evaluate", self._scan_count, len(candidates))

            for buy in candidates:
                if buy["token_address"] in held_tokens:
                    continue
                result = await self._copy_trade(buy)
                if result:
                    actions.append(result)
                    held_tokens.add(buy["token_address"])
                    open_trades = await self.db.get_open_trades()
                    if len([t for t in open_trades if not t.get("needs_reconcile")]) \
                            >= settings.MAX_OPEN_POSITIONS:
                        break

            if self._skip_reasons:
                logger.info("Scan #%d skips: %s", self._scan_count,
                            ", ".join(f"{k}={v}" for k, v in sorted(self._skip_reasons.items())))

        except Exception as e:
            logger.error("Scan error: %s", e, exc_info=True)

        return actions

    def _prune_memory(self):
        """Bound the in-memory dedup structures (they used to grow forever)."""
        cutoff = time.monotonic() - 86400
        if len(self._known_trades) > MAX_KNOWN_TRADES:
            self._known_trades = {k: v for k, v in self._known_trades.items() if v > cutoff}
            if len(self._known_trades) > MAX_KNOWN_TRADES:
                keep = sorted(self._known_trades.items(), key=lambda kv: -kv[1])[:MAX_KNOWN_TRADES // 2]
                self._known_trades = dict(keep)
        if len(self._traded_tokens) > MAX_TRADED_TOKENS:
            self._traded_tokens = {k: v for k, v in self._traded_tokens.items() if v > cutoff}
        if len(self._handle_sightings) > 5_000:
            self._handle_sightings = dict(
                sorted(self._handle_sightings.items(), key=lambda kv: -kv[1])[:1_000]
            )
        if len(self._seen_alerts) > 10_000:
            self._seen_alerts = {k: v for k, v in self._seen_alerts.items() if v > cutoff}
        for mint in list(self._token_recent_buyers.keys()):
            fresh = [b for b in self._token_recent_buyers[mint]
                     if time.monotonic() - b["ts"] <= 1800]
            if fresh:
                self._token_recent_buyers[mint] = fresh
            else:
                del self._token_recent_buyers[mint]

    # ──────────────────────────────────────────────
    #  Candidate sourcing — the live alerts feed
    #
    #  This is the signal source that makes the bot viable. Measured against the live API
    #  on 2026-10-02:
    #
    #    /v2/users/<handle>/trades|positions  — 1,391 open positions sampled across the
    #        top 40 traders. 28% Solana, and ZERO under an hour old. Copying these means
    #        buying into positions the whale entered hours or days ago.
    #
    #    /v2/alerts                           — 50 events, ALL under 15 minutes old
    #        (median ~4 min), 52% Solana, with explicit buy/sell types and usdValue.
    #
    #  The free plan delays this feed by 15s (confirmed in the websocket welcome frame),
    #  which is acceptable. The old code polled the per-trader endpoints and never touched
    #  the alerts feed.
    # ──────────────────────────────────────────────


    # ──────────────────────────────────────────────
    #  FOMO credit budget
    #
    #  The free tier is 250,000 credits/MONTH. /v2/alerts costs 125, a leaderboard
    #  window 250, resolving a trader 2,500. Polling alerts every 60s costs 180,000 a
    #  DAY, so an unguarded fallback exhausts the month in under two days and the bot
    #  then goes silently blind. Spend is tracked per UTC day and the alert poll
    #  interval is derived from what is left.
    # ──────────────────────────────────────────────

    async def _credit_state(self) -> tuple[str, int]:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._credit_day != today:
            self._credit_day = today
            try:
                self._credits_spent = int(await self.db.get_state(f"credits:{today}", "0"))
            except (ValueError, TypeError):
                self._credits_spent = 0
        return today, self._credits_spent

    async def _spend_credits(self, n: int, what: str = "") -> None:
        today, spent = await self._credit_state()
        self._credits_spent = spent + n
        try:
            await self.db.set_state(f"credits:{today}", str(self._credits_spent))
        except Exception:
            pass
        if self._credits_spent > settings.DAILY_CREDIT_BUDGET:
            logger.warning(
                "FOMO credits for today: %d/%d spent (%s) — alert polling will slow down",
                self._credits_spent, settings.DAILY_CREDIT_BUDGET, what,
            )

    def _ws_delivering_fresh(self) -> bool:
        """
        Is the websocket actually a usable signal source right now?

        True only while the socket is up AND it has delivered an alert fresh enough to
        act on recently. A newly connected socket gets a grace period so we do not pay
        for REST polls during the normal replay burst that follows a connect.
        """
        if not self._ws_connected:
            return False
        now = time.monotonic()
        if now - self._ws_connected_at < settings.WS_FRESH_GRACE_SECONDS:
            return True
        return (now - self._ws_last_fresh) < settings.WS_FRESH_TIMEOUT_SECONDS

    async def _alert_poll_interval(self) -> float:
        """
        Seconds to wait before the next REST alert poll.

        Derived from credits remaining and seconds remaining in the UTC day, so a fresh
        budget polls fast and a depleted one stretches out instead of going over.
        """
        _, spent = await self._credit_state()
        remaining = settings.DAILY_CREDIT_BUDGET - spent
        if remaining <= 0:
            return 3600.0

        now = datetime.now(timezone.utc)
        end = now.replace(hour=23, minute=59, second=59, microsecond=0)
        secs_left = max(60.0, (end - now).total_seconds())

        affordable = max(1.0, remaining / 125.0)
        sustainable = secs_left / affordable
        # Never faster than 60s, never slower than the configured ceiling.
        return max(60.0, min(settings.ALERT_POLL_INTERVAL_SECONDS, sustainable))

    async def _fetch_alerts(self, force: bool = False) -> list[dict]:
        """
        Pull fresh alerts via REST, de-duplicated by alert id.

        Rate/credit limited on purpose: at 125 credits a call, polling every minute would
        burn the entire monthly free-tier budget in under two days. The websocket carries
        the live flow; this is the safety net for when it is down.
        """
        now = time.monotonic()
        if not force:
            # Websocket genuinely delivering actionable alerts: REST is only a safety
            # net, poll rarely. This used to test _ws_connected, which an open socket
            # replaying stale backlog satisfies — so the bot would sit for two hours
            # between polls while discarding everything the socket handed it.
            if (settings.PREFER_WEBSOCKET and self._ws_delivering_fresh()
                    and now - self._last_alert_poll < settings.ALERT_POLL_INTERVAL_SECONDS):
                return []
            # Websocket down: poll as fast as the remaining credit budget sustains.
            interval = await self._alert_poll_interval()
            if now - self._last_alert_poll < interval:
                return []
        self._last_alert_poll = now
        self._alert_polls += 1
        await self._spend_credits(125, "alerts")

        session = await self._get_session()
        # Server-side filters: the API supports ?type= and ?chain=, so we ask only for
        # actionable events instead of paying to download thesis/perp/recap noise
        # (~32% of the raw feed) and filtering it client-side.
        params = {"limit": str(int(settings.ALERT_FEED_LIMIT))}
        if settings.LIVE_SOLANA_ONLY and settings.TRADING_MODE == "LIVE":
            params["chain"] = "solana"
        # `cursor` gives exactly-once resume. `since` is INCLUSIVE and alert timestamps
        # are not unique (the API warns ~25 of 200 consecutive alerts share a ts), so
        # `since` re-delivers every event at the boundary millisecond.
        if self._alert_cursor:
            params["cursor"] = self._alert_cursor

        try:
            async with session.get(f"{FOMO_API}/v2/alerts", params=params,
                                   timeout=aiohttp.ClientTimeout(total=12)) as resp:
                if resp.status != 200:
                    logger.warning("Alerts feed HTTP %d", resp.status)
                    return []
                data = await resp.json()
        except Exception as e:
            logger.warning("Alerts feed error: %s", e)
            return []

        alerts = data.get("alerts")
        if not isinstance(alerts, list):
            return []

        nxt = data.get("nextCursor")
        if nxt:
            self._alert_cursor = nxt
        self._alert_cursor_ts = data.get("newestTs")

        out = []
        for a in alerts:
            aid = a.get("id")
            if not aid or aid in self._seen_alerts:
                continue
            self._seen_alerts[aid] = time.monotonic()
            out.append(a)

        # Oldest first so a buy and a later sell of the same token are applied in order.
        out.sort(key=lambda a: a.get("ts") or 0)
        return out

    def _alert_age_seconds(self, alert: dict) -> float | None:
        ts = alert.get("ts")
        if not ts:
            return None
        try:
            ts = float(ts)
            seconds = ts / 1000.0 if ts > 1e11 else ts
            return max(0.0, datetime.now(timezone.utc).timestamp() - seconds)
        except (TypeError, ValueError):
            return None

    async def process_alerts(self) -> tuple[list[dict], list[dict]]:
        """
        Handle one batch of alerts.

        Returns (buy_candidates, mirrored_exits). Sells are mirrored FIRST and
        unconditionally — exiting a position must never be gated on the halt flag or the
        position count.
        """
        alerts = await self._fetch_alerts()
        if not alerts:
            return [], []

        exits = []
        candidates = []

        for a in alerts:
            kind = (a.get("alertType") or a.get("type") or "").lower()
            chain = (a.get("chain") or "").lower()
            mint = a.get("tokenAddress") or ""
            handle = a.get("trader") or ""
            usd = a.get("usdValue")
            usd = float(usd) if usd is not None else 0.0
            age = self._alert_age_seconds(a)

            if kind == "sell":
                # Score the trader on this close whether or not we hold the token.
                await self._observe_close(a)
                if settings.MIRROR_WHALE_SELLS and mint:
                    exits.extend(await self._mirror_sell(handle, mint, usd, a.get("token")))
                continue

            if kind != "buy":
                self._note_skip(f"alert:{kind or 'unknown'}")
                continue
            if not mint:
                self._note_skip("alert:no_token_address")
                continue
            if mint in SKIP_MINTS:
                continue
            if settings.LIVE_SOLANA_ONLY and settings.TRADING_MODE == "LIVE" and chain != "solana":
                self._note_skip(f"chain:{chain or 'unknown'}")
                continue
            if age is None or age > settings.MAX_SIGNAL_AGE_SECONDS:
                self._note_skip("too_stale")
                continue
            if usd < settings.MIN_WHALE_COST_BASIS_USD:
                self._note_skip("whale_size_too_small")
                continue

            self._handle_sightings[handle] = self._handle_sightings.get(handle, 0) + 1
            trader = await self._trader_for(handle)
            if not trader:
                self._note_skip("trader_unverified")
                continue
            if trader.get("unverified") and usd < settings.UNVERIFIED_MIN_WHALE_USD:
                self._note_skip("unverified_below_conviction_floor")
                continue

            candidates.append({
                "token_address": mint,
                "token_symbol": a.get("token") or "",
                "chain": chain or "solana",
                "trader_handle": handle,
                "trader_score": trader["score"],
                "trader_pnl": trader["pnl"],
                "trader_roi_pct": trader.get("roi_pct", 0.0),
                "trader_followers": trader["followers"],
                "trade_id": a.get("tradeId") or a.get("id") or "",
                "whale_cost_usd": usd,
                "whale_unrealized_usd": 0.0,
                "conviction": min(1.5, max(0.5,
                                  (usd / settings.WHALE_CONVICTION_ANCHOR_USD) ** 0.35)),
                "age_seconds": age,
                "source": "alerts",
            })
            logger.info(
                "ALERT BUY: @%s (score %.1f) bought %s for $%.0f, %.0fs ago",
                handle, trader["score"], a.get("token") or mint[:10], usd, age,
            )

        return candidates, exits



    async def backfill_scout(self) -> dict:
        """
        Seed the trader record from the alert feed's buffered history.

        Without this the scout restarts empty after every deploy — which on a host with
        no persistent disk is every deploy — and the bot trades nothing for hours while
        it re-learns traders it already knew.
        """
        if not settings.SCOUT_ENABLED or not FOMO_API_KEY:
            return {"pages": 0, "closes": 0}

        existing = await self.db.get_scouted_traders(min_closes=1, limit=1)
        if existing:
            logger.info("Scout record already populated — skipping backfill")
            return {"pages": 0, "closes": 0, "skipped": True}

        session = await self._get_session()
        # `before` walks BACKWARD through history. The previous implementation used
        # `cursor`, which resumes FORWARD toward newer alerts — so page 2 was always
        # empty and the scout only ever saw the most recent couple of hours.
        before = None
        pages = closes = 0
        oldest = newest = None

        logger.info("Backfilling trader scout from alert history (up to %d pages)...",
                    settings.SCOUT_BACKFILL_PAGES)

        for _ in range(max(0, settings.SCOUT_BACKFILL_PAGES)):
            params = {"limit": "200", "type": "sell"}
            if before:
                params["before"] = before
            try:
                await self._fomo_throttle()
                async with session.get(f"{FOMO_API}/v2/alerts", params=params,
                                       timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status == 429:
                        self._note_rate_limited()
                        break
                    if resp.status != 200:
                        logger.warning("Scout backfill: HTTP %d", resp.status)
                        break
                    data = await resp.json()
            except Exception as e:
                logger.warning("Scout backfill error: %s", e)
                break

            await self._spend_credits(125, "scout backfill")
            pages += 1
            batch = data.get("alerts") or []
            if not batch:
                break

            for a in batch:
                ts = a.get("ts")
                if ts:
                    oldest = min(oldest, ts) if oldest else ts
                    newest = max(newest, ts) if newest else ts
                # Register the id the same way the live paths do. Without this the
                # websocket's replay buffer re-delivers alerts the backfill already
                # counted, double-weighting whichever traders happen to sit in the
                # overlap window and corrupting the record we size positions from.
                aid = a.get("id") or a.get("eventId")
                if aid:
                    if aid in self._seen_alerts:
                        continue
                    self._seen_alerts[aid] = time.monotonic()
                before = self._scout_observations
                await self._observe_close(a)
                closes += self._scout_observations - before

            # Opaque "<ts>.<id>" value; the API rejects a bare timestamp.
            before = data.get("oldestCursor")
            if not before or not data.get("hasMore"):
                break
            # pacing is handled by _fomo_throttle, which knows the per-minute cap

        span_h = ((newest - oldest) / 1000 / 3600) if (oldest and newest) else 0.0
        rows = await self.db.get_scouted_traders(min_closes=settings.MIN_OBSERVED_SELLS,
                                                 limit=500)
        qualified = 0
        for r in rows:
            if await self._scout_trader(r["handle"]):
                qualified += 1

        logger.info(
            "Scout backfill: %d pages, %d closes over ~%.1fh, %d traders with >=%d closes, "
            "%d qualify to copy",
            pages, closes, span_h, len(rows), settings.MIN_OBSERVED_SELLS, qualified,
        )
        return {"pages": pages, "closes": closes, "hours": span_h,
                "with_min_closes": len(rows), "qualified": qualified}

    async def _observe_close(self, alert: dict) -> None:
        """
        Record one observed position close for trader scouting.

        Called for every sell alert in the feed, not only tokens we hold: a record built
        from our own handful of positions would take months, while the full feed carries
        ~130 sells/hour and builds a usable record within hours.
        """
        if not settings.SCOUT_ENABLED:
            return
        handle = alert.get("trader")
        if not handle:
            return
        # Only realizedPnlUsd is evidence. The old fallback to usdValue was dangerous:
        # usdValue is the gross size of the trade, so a trader dumping a loser for
        # $5,000 would have been recorded as a $5,000 WIN — inflating the record of
        # exactly the traders we most need to avoid. Verified 2026-10-03 that 200/200
        # sell alerts carry realizedPnlUsd, so nothing is lost by requiring it.
        realized = alert.get("realizedPnlUsd")
        if realized is None:
            return
        try:
            realized = float(realized)
        except (TypeError, ValueError):
            return
        # Dust closes are noise, not evidence.
        if abs(realized) < settings.SCOUT_MIN_SELL_USD:
            return
        try:
            await self.db.record_trader_close(handle, realized)
            self._scout_observations += 1
        except Exception as e:
            logger.debug("scout: could not record close for @%s: %s", handle, e)

    async def _mirror_sell(self, handle: str, mint: str, usd: float, symbol: str) -> list[dict]:
        """
        The whale we copied is selling — so do we.

        This is the piece that makes this an actual copy-trading bot. Previously the bot
        copied entries only and invented its own exits, so it was never running the
        strategy it was advertising.
        """
        exits = []
        try:
            open_trades = await self.db.get_open_trades()
        except Exception as e:
            logger.error("mirror sell: could not read open trades: %s", e)
            return exits

        for t in open_trades:
            if t.get("token_address") != mint:
                continue
            # Only mirror the trader we actually followed into this position.
            if (t.get("trader_handle") or "").lower() != (handle or "").lower():
                continue

            # Judge the sell against the WHALE's own entry size, not ours. Comparing
            # their sell to our position would be meaningless — they trade in thousands,
            # we trade in tens.
            whale_entry = float(t.get("whale_entry_usd") or 0.0)
            if whale_entry > 0 and usd > 0:
                frac = usd / whale_entry
                if frac < settings.MIRROR_SELL_MIN_FRACTION:
                    logger.info(
                        "Whale @%s trimmed %s by $%.0f of a $%.0f position (%.0f%%) "
                        "— below the %.0f%% mirror threshold, holding",
                        handle, symbol or mint[:10], usd, whale_entry, frac * 100,
                        settings.MIRROR_SELL_MIN_FRACTION * 100,
                    )
                    continue

            logger.info("MIRROR EXIT: @%s sold %s — closing our trade #%d",
                        handle, symbol or mint[:10], t["id"])
            res = await self.paper_trader.exit_position_now(
                t["id"], status="CLOSED_WHALE_EXIT",
                reason=f"@{handle} sold (${usd:,.0f})",
            )
            if res:
                res["mirrored_from"] = handle
                exits.append(res)
                if self._notify_fn:
                    try:
                        await self._notify_fn({
                            "action": "WHALE_EXIT_MIRRORED",
                            "trade_id": t["id"],
                            "token_symbol": res.get("token_symbol"),
                            "pnl_usd": res.get("total_pnl_usd", res.get("pnl_usd", 0)),
                            "pnl_pct": res.get("pnl_pct", 0),
                            "details": (
                                f"@{handle} exited {symbol or mint[:10]} (${usd:,.0f} realized) "
                                f"— mirrored our exit automatically."
                            ),
                        })
                    except Exception as e:
                        logger.error("mirror-exit notification failed: %s", e)
        return exits


    # ──────────────────────────────────────────────
    #  Trader scout scoring
    # ──────────────────────────────────────────────

    @staticmethod
    def _scout_score(closes: int, wins: int, gross_win: float, gross_loss: float) -> float:
        """
        Score a trader from positions WE watched them close. Same 0-100 scale as the
        leaderboard score so the two are interchangeable downstream.

        Win rate alone is gameable by a trader who takes many tiny wins and rare huge
        losses, so profit factor (gross wins / gross losses) carries the most weight.

        Sample size SCALES the edge rather than adding to it. Added, it let a trader with
        4 observed closes and 4 wins score 91 — the same sizing tier as a leaderboard pro
        with 3,886 trades — so the bot would take a full-size position on four data
        points, which is noise. Scaled, the same trader lands just above the copy floor
        and gets the smallest position, and the score climbs toward full size only as the
        record we actually watched gets long enough to mean something.
        """
        if closes <= 0:
            return 0.0
        win_rate = wins / closes
        pf = (gross_win / gross_loss) if gross_loss > 0 else (3.0 if gross_win > 0 else 0.0)

        wr_pts = min(45.0, win_rate * 60.0)              # 50% -> 30, 75%+ -> 45
        pf_pts = max(0.0, min(50.0, (pf - 1.0) * 33.0))  # 1.0 -> 0, 2.0 -> 33, 2.5+ -> 50
        edge = wr_pts + pf_pts                           # 95 for a flawless record

        # 4 closes -> 0.69, 10 -> 0.78, 20 -> 0.87, 40+ -> 1.00. A scouted trader needs a
        # genuinely long watched record before they are sized like a proven one.
        confidence = 0.55 + 0.45 * (min(closes, 40) / 40.0) ** 0.5
        return round(min(100.0, edge * confidence), 1)

    async def _scout_trader(self, handle: str) -> dict | None:
        """A trader we have personally watched close enough positions profitably."""
        if not settings.SCOUT_ENABLED or not handle:
            return None
        obs = await self.db.get_trader_observation(handle)
        if not obs:
            return None
        closes = int(obs.get("closes") or 0)
        if closes < settings.MIN_OBSERVED_SELLS:
            return None
        realized = float(obs.get("realized_usd") or 0.0)
        if realized <= 0:
            return None
        score = self._scout_score(
            closes, int(obs.get("wins") or 0),
            float(obs.get("gross_win_usd") or 0.0),
            float(obs.get("gross_loss_usd") or 0.0))
        if score < settings.MIN_SCOUT_SCORE:
            return None
        return {
            "handle": handle,
            "display_name": handle,
            "pnl": realized,
            "volume": float(obs.get("gross_win_usd") or 0) + float(obs.get("gross_loss_usd") or 0),
            "trades": closes,
            "followers": 0,
            "score": score,
            "roi_pct": 0.0,
            "window": "scouted",
            "scouted": True,
        }

    async def _resolve_trader(self, handle: str) -> dict | None:
        """
        Look up a trader who is not on any cached leaderboard, score them, and remember
        the verdict permanently.

        Only 8% of traders appearing in the alerts feed are on a leaderboard, so without
        this the bot ignores ~92% of live signals. But /v2/users/{handle} costs 2,500
        credits against a 250,000/month free tier, so this is budgeted hard and the result
        is cached in the DB forever — a trader's historical record barely moves, and a
        handle we have already judged never costs anything again.
        """
        if not handle:
            return None

        if handle in self._resolved_cache:
            return self._resolved_cache[handle]

        # Persistent cache survives the restarts an ephemeral disk forces on us.
        cached = await self.db.get_state(f"trader_q:{handle}")
        if cached:
            try:
                rec = json.loads(cached)
                trader = rec if rec.get("score", 0) >= settings.MIN_TRUST_SCORE_TO_COPY else None
                self._resolved_cache[handle] = trader
                return trader
            except Exception:
                pass

        if not settings.RESOLVE_UNKNOWN_TRADERS:
            return None

        # Spend the budget on traders who keep showing up, not the first stranger of the
        # day. A handle that produces repeated qualifying buys is worth 2,500 credits;
        # one we may never see again is not.
        sightings = self._handle_sightings.get(handle, 0)
        if sightings < settings.RESOLVE_AFTER_SIGHTINGS:
            self._note_skip("awaiting_repeat_sightings")
            return None

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._resolution_day != today:
            self._resolution_day = today
            stored = await self.db.get_state(f"resolutions:{today}", "0")
            try:
                self._resolutions_today = int(stored)
            except ValueError:
                self._resolutions_today = 0

        if self._resolutions_today >= settings.MAX_TRADER_RESOLUTIONS_PER_DAY:
            self._note_skip("resolution_budget_spent")
            return None

        # Reserve the slot BEFORE awaiting the HTTP call. Several alerts are processed in
        # the same batch, and an await here let three lookups past a budget of two.
        self._resolutions_today += 1
        await self.db.set_state(f"resolutions:{today}", str(self._resolutions_today))
        await self._spend_credits(2500, f"resolve/{handle}")

        session = await self._get_session()
        try:
            async with session.get(f"{FOMO_API}/v2/users/{handle}",
                                   timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    # A miss costs only 250 credits, so don't burn the daily budget on it.
                    logger.debug("Trader resolve @%s -> HTTP %d", handle, resp.status)
                    return None
                d = await resp.json()
        except Exception as e:
            logger.debug("Trader resolve @%s failed: %s", handle, e)
            return None

        pnl = float(d.get("pnlUsd") or 0)
        volume = float(d.get("totalVolume") or d.get("volumeUsd") or 0)
        trades_n = int(d.get("numTrades") or d.get("trades") or 0)
        followers = int(d.get("followers") or 0)
        score = self._score_trader(pnl, volume, trades_n, followers)

        rec = {
            "handle": handle,
            "display_name": d.get("displayName") or handle,
            "pnl": pnl,
            "volume": volume,
            "trades": trades_n,
            "followers": followers,
            "score": score,
            "roi_pct": (pnl / max(volume, 1.0)) * 100,
            "window": "resolved",
            "verified": bool(d.get("verified")),
            "avg_hold_s": d.get("averageHoldTimeSeconds"),
        }
        await self.db.set_state(f"trader_q:{handle}", json.dumps(rec))

        logger.info(
            "RESOLVED @%s: score %.1f (edge %.2f%%, %d trades, %d followers) — %s "
            "[%d/%d resolutions used today]",
            handle, score, rec["roi_pct"], trades_n, followers,
            "QUALIFIES" if score >= settings.MIN_TRUST_SCORE_TO_COPY else "below floor",
            self._resolutions_today, settings.MAX_TRADER_RESOLUTIONS_PER_DAY,
        )

        trader = rec if score >= settings.MIN_TRUST_SCORE_TO_COPY else None
        self._resolved_cache[handle] = trader
        if trader:
            self._elite_traders.setdefault(handle, trader)
        return trader

    async def _trader_for(self, handle: str) -> dict | None:
        """
        Leaderboard hit, else a trader we have SCOUTED ourselves, else a paid resolution,
        else the unverified fallback.

        The scout comes before the paid lookup deliberately: it costs nothing and is
        based on positions we watched them actually close, which is better evidence than
        a leaderboard ranking snapshot.
        """
        trader = self._elite_traders.get(handle)
        if trader:
            return trader

        trader = await self._scout_trader(handle)
        if trader:
            return trader

        trader = await self._resolve_trader(handle)
        if trader:
            return trader

        if settings.ALLOW_UNVERIFIED_TRADERS:
            # Opt-in: trade on signal strength with no skill filter. Scored at the floor so
            # sizing lands in its smallest tier, and the caller additionally enforces
            # UNVERIFIED_MIN_WHALE_USD before this is used.
            return {
                "handle": handle,
                "display_name": handle,
                "pnl": 0.0,
                "volume": 0.0,
                "trades": 0,
                "followers": 0,
                "score": float(settings.MIN_TRUST_SCORE_TO_COPY),
                "roi_pct": 0.0,
                "window": "unverified",
                "unverified": True,
            }
        return None

    async def _fetch_trader_buys(self, trader: dict) -> list[dict]:
        """
        Fresh open positions for one trader.

        `/trades` and `/positions` were both polled before, but they return identical
        payloads (verified live — both respond with "kind":"trades"), so every candidate
        was processed twice. We use /trades and fall back to /positions only if it fails,
        since /trades now advertises a deprecation header.
        """
        handle = trader["handle"]
        session = await self._get_session()
        payload = None

        for path in (f"/v2/users/{handle}/trades", f"/v2/users/{handle}/positions"):
            try:
                async with session.get(f"{FOMO_API}{path}",
                                       timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        payload = await resp.json()
                        break
                    logger.debug("FOMO %s -> HTTP %d", path, resp.status)
            except Exception as e:
                logger.debug("FOMO %s error: %s", path, e)

        if not payload:
            return []

        trades = payload.get("trades")
        if not isinstance(trades, list):
            return []

        out = []
        now = datetime.now(timezone.utc)

        for tr in trades:
            token = tr.get("token") or {}
            mint = token.get("address") or ""
            if not mint or mint in SKIP_MINTS:
                continue
            if tr.get("status") != "open":
                continue

            chain = (tr.get("chain") or "solana").lower()
            # LIVE execution exists only for Solana — drop other chains at the source
            # instead of spending price and safety API calls on them.
            if settings.LIVE_SOLANA_ONLY and settings.TRADING_MODE == "LIVE" and chain != "solana":
                self._note_skip(f"chain:{chain}")
                continue

            # AGE BOUND on every path. The old /positions path had none at all.
            age = None
            created = tr.get("createdAt") or tr.get("openedAt")
            if created:
                try:
                    opened = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
                    age = (now - opened).total_seconds()
                except Exception:
                    age = None
            if age is None:
                self._note_skip("no_timestamp")
                continue
            if age > settings.MAX_SIGNAL_AGE_SECONDS:
                self._note_skip("too_stale")
                continue

            cost = float(tr.get("costBasisUsd") or 0)
            if cost < settings.MIN_WHALE_COST_BASIS_USD:
                self._note_skip("whale_size_too_small")
                continue

            trade_id = tr.get("tradeId") or ""
            key = f"{handle}:{mint}:{trade_id}"
            if key in self._known_trades:
                continue
            self._known_trades[key] = time.monotonic()

            # Conviction: how big is this for them, relative to our anchor.
            conviction = min(1.5, max(0.5, (cost / settings.WHALE_CONVICTION_ANCHOR_USD) ** 0.35))

            out.append({
                "token_address": mint,
                "token_symbol": token.get("symbol") or "",
                "chain": chain,
                "trader_handle": handle,
                "trader_score": trader["score"],
                "trader_pnl": trader["pnl"],
                "trader_roi_pct": trader.get("roi_pct", 0.0),
                "trader_followers": trader["followers"],
                "trade_id": trade_id,
                "whale_cost_usd": cost,
                "whale_unrealized_usd": float(tr.get("unrealizedPnlUsd") or 0),
                "conviction": conviction,
                "age_seconds": age,
            })

            logger.info(
                "CANDIDATE: @%s (score %.1f) opened %s $%.0f  %.0fs ago  conviction %.2f",
                handle, trader["score"], token.get("symbol") or mint[:10], cost, age, conviction,
            )

        return out

    # ──────────────────────────────────────────────
    #  WebSocket (real-time, when available)
    # ──────────────────────────────────────────────

    async def start_realtime_feed(self):
        if not FOMO_API_KEY:
            logger.warning("Real-time feed disabled: FOMO_API_KEY is not set")
            return
        backoff = 10
        while True:
            try:
                session = await self._get_session()
                async with session.ws_connect(FOMO_WS, headers=self._headers(),
                                              heartbeat=30) as ws:
                    self._ws_connected = True
                    self._ws_connected_at = time.monotonic()
                    backoff = 10
                    logger.info("Connected to FOMO real-time alerts")
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await self._handle_ws_alert(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE,
                                          aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                            break
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("FOMO websocket unavailable (%s). Retrying in %ds", e, backoff)
            finally:
                self._ws_connected = False
            try:
                await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                break
            backoff = min(300, backoff * 2)

    async def _handle_ws_alert(self, raw: str):
        """
        Handle one websocket frame.

        The old handler was effectively dead because of field-name mismatches. The real
        envelope (verified live) is:

            {"type": "alert", "alertType": "buy"|"sell"|"perp"|"thesis",
             "trader": "...", "tokenAddress": "...", "chain": "solana",
             "usdValue": 14993.25, "ts": 1790950265000, "id": "alrt_..."}

        The old code tested `alert["type"]` against ("buy", ...) — which matched the
        literal string "alert" — and then looked for `token_address` / `mint` / `contract`,
        none of which exist. It never found an address, so it never copied anything.
        """
        try:
            alert = json.loads(raw)
        except json.JSONDecodeError:
            return

        try:
            envelope = (alert.get("type") or "").lower()
            if envelope == "welcome":
                logger.info(
                    "FOMO feed: delay %ss, heartbeat %ss, realtime=%s%s",
                    alert.get("delaySeconds"), alert.get("heartbeatSeconds"),
                    alert.get("realtime"),
                    f" — {alert.get('note')}" if alert.get("note") else "",
                )
                return
            if envelope in ("heartbeat", "ping", "pong"):
                return

            aid = alert.get("id")
            if aid:
                if aid in self._seen_alerts:
                    return      # already handled via REST poll or an earlier replay
                self._seen_alerts[aid] = time.monotonic()

            kind = (alert.get("alertType") or "").lower()
            handle = alert.get("trader") or ""
            mint = alert.get("tokenAddress") or ""
            chain = (alert.get("chain") or "solana").lower()
            usd = alert.get("usdValue")
            usd = float(usd) if usd is not None else 0.0

            # Record whether this socket is delivering anything we could act on, before
            # any filter runs. Judged on EVERY alert rather than only the ones that pass
            # the trader gate: this measures the feed, not our appetite for it.
            _age = self._alert_age_seconds(alert)
            if _age is not None:
                if _age <= settings.MAX_SIGNAL_AGE_SECONDS:
                    self._ws_last_fresh = time.monotonic()
                    self._ws_fresh_frames += 1
                else:
                    self._ws_stale_frames += 1

            # Mirror exits first and unconditionally, and score the trader on this
            # close whether or not we hold the token.
            if kind == "sell":
                await self._observe_close(alert)
                if settings.MIRROR_WHALE_SELLS and mint:
                    await self._mirror_sell(handle, mint, usd, alert.get("token"))
                return

            if kind != "buy" or not mint or mint in SKIP_MINTS:
                return

            self._funnel_hit("1 buys seen")
            if mint in self._traded_tokens:
                self._note_skip("ws:already traded this token")
                return
            if settings.LIVE_SOLANA_ONLY and settings.TRADING_MODE == "LIVE" and chain != "solana":
                self._note_skip(f"ws:chain {chain or 'unknown'}")
                return

            self._funnel_hit("2 on solana")
            if usd < settings.MIN_WHALE_COST_BASIS_USD:
                self._note_skip("ws:whale size below floor")
                return

            self._funnel_hit("3 whale size ok")
            self._handle_sightings[handle] = self._handle_sightings.get(handle, 0) + 1
            trader = await self._trader_for(handle)
            if not trader:
                self._note_skip("ws:trader unverified")
                return
            if trader.get("unverified") and usd < settings.UNVERIFIED_MIN_WHALE_USD:
                self._note_skip("unverified_below_conviction_floor")
                return

            self._funnel_hit("4 trader trusted")
            age = self._alert_age_seconds(alert) or 0.0
            if age > settings.MAX_SIGNAL_AGE_SECONDS:
                self._note_skip(
                    f"ws:too stale ({'replay' if alert.get('replay') else 'live'})")
                return

            self._funnel_hit("5 fresh enough")

            if await self.db.is_halted():
                self._note_skip("ws:halted")
                return
            open_trades = await self.db.get_open_trades()
            if len([t for t in open_trades if not t.get("needs_reconcile")]) \
                    >= settings.MAX_OPEN_POSITIONS:
                self._note_skip("ws:at max open positions")
                return
            if any(t["token_address"] == mint for t in open_trades):
                self._note_skip("ws:already holding this token")
                return

            self._funnel_hit("6 sent to copy")
            logger.info("REAL-TIME BUY: @%s bought %s for $%.0f (%.0fs ago)",
                        handle, alert.get("token") or mint[:10], usd, age)

            result = await self._copy_trade({
                "token_address": mint,
                "token_symbol": alert.get("token") or "",
                "chain": chain,
                "trader_handle": handle,
                "trader_score": trader["score"],
                "trader_pnl": trader["pnl"],
                "trader_roi_pct": trader.get("roi_pct", 0.0),
                "trader_followers": trader["followers"],
                "trade_id": alert.get("tradeId") or aid or "",
                "whale_cost_usd": usd,
                "whale_unrealized_usd": 0.0,
                "conviction": min(1.5, max(0.5,
                                  (usd / settings.WHALE_CONVICTION_ANCHOR_USD) ** 0.35)),
                "age_seconds": age,
                "source": "websocket",
            })
            if result and self._notify_fn:
                await self._notify_fn(result)
        except Exception as e:
            logger.error("WebSocket alert error: %s", e, exc_info=True)

    # ──────────────────────────────────────────────
    #  Copy execution
    # ──────────────────────────────────────────────

    async def _copy_trade(self, buy: dict) -> dict | None:
        token_addr = buy["token_address"]
        chain = buy.get("chain", "solana")
        handle = buy.get("trader_handle", "")
        symbol_hint = buy.get("token_symbol") or token_addr[:10]

        allowed = [c.strip().lower() for c in settings.ALLOWED_CHAINS.split(",") if c.strip()]
        if allowed and chain.lower() not in allowed:
            self._note_skip(f"chain_not_allowed:{chain}")
            return None

        on_cd, until = await self.db.is_trader_on_cooldown(handle)
        if on_cd:
            logger.info("SKIP %s: @%s on cooldown until %s", symbol_hint, handle, until)
            self._note_skip("trader_cooldown")
            return None

        tok_cd, cd_reason = await self.db.is_token_on_cooldown(
            token_addr, cooldown_hours=settings.TOKEN_COOLDOWN_HOURS
        )
        if tok_cd:
            logger.info("SKIP %s: token on cooldown (%s)", symbol_hint, cd_reason)
            self._note_skip("token_cooldown")
            return None

        try:
            # 1. Price — two sources must agree before we risk money on this number.
            price_data = await self.market_data.get_token_price(
                token_addr, chain, require_consensus=settings.REQUIRE_PRICE_CONSENSUS
            )
            if not price_data or price_data.get("price_usd", 0) <= 0:
                logger.info("SKIP %s: no reliable price (sources disagreed or unavailable)", symbol_hint)
                self._note_skip("no_reliable_price")
                return None

            entry_price = float(price_data["price_usd"])
            symbol = price_data.get("symbol") or buy.get("token_symbol") or "UNKNOWN"
            liquidity = price_data.get("liquidity_usd")

            # 2. Liquidity floor — fails CLOSED when unknown (never fabricated now)
            if liquidity is None:
                logger.info("SKIP %s: liquidity unknown — failing closed", symbol)
                self._note_skip("liquidity_unknown")
                return None
            if liquidity < settings.MIN_LIQUIDITY_USD:
                logger.info("SKIP %s: liquidity $%.0f < $%.0f", symbol, liquidity,
                            settings.MIN_LIQUIDITY_USD)
                self._note_skip("low_liquidity")
                return None

            # 3. Don't chase a vertical candle
            spike = price_data.get("price_change_5m", 0) or 0
            if spike >= settings.MAX_5M_SPIKE_PCT:
                logger.info("SKIP %s: 5m spike +%.1f%% >= %.1f%%", symbol, spike,
                            settings.MAX_5M_SPIKE_PCT)
                self._note_skip("overextended")
                return None

            # 4. Safety
            safety = await self.token_checker.check_token_safety(token_addr, chain)

            # 5. Trust: leaderboard quality, adjusted by OUR realized results with them
            trust_score = float(buy.get("trader_score", 0.0))
            reputation = await self.db.get_trader_reputation(handle)
            rep_trades = reputation.get("trades", 0) or 0
            if rep_trades >= 3:
                win_rate = reputation.get("win_rate", 50.0)
                if win_rate >= 60:
                    trust_score = min(100.0, trust_score + 6)
                elif win_rate < 35:
                    trust_score = max(0.0, trust_score - 15)

            # Whale convergence: multiple independent elite traders into the same token
            # within 30 minutes is a genuinely stronger signal.
            now_ts = time.monotonic()
            buyers = [b for b in self._token_recent_buyers.get(token_addr, [])
                      if now_ts - b["ts"] <= 1800]
            others = sorted({b["handle"] for b in buyers if b["handle"] != handle})
            conviction = float(buy.get("conviction", 1.0))
            if others:
                trust_score = min(100.0, trust_score + 8)
                conviction = min(1.5, conviction * 1.25)
                logger.info("WHALE CONVERGENCE on %s: @%s joins @%s", symbol, handle,
                            ", @".join(others))
            buyers.append({"handle": handle, "ts": now_ts})
            self._token_recent_buyers[token_addr] = buyers

            # 6. Size it
            portfolio = await self.db.get_portfolio()
            balance = float(portfolio["current_balance"]) if portfolio else 0.0
            position_size = self.risk_manager.calculate_position_size(
                trust_score=trust_score, current_balance=balance,
                conviction=conviction, liquidity_usd=liquidity,
            )
            if position_size <= 0:
                logger.info("SKIP %s: computed position size is zero (trust %.1f, balance $%.2f)",
                            symbol, trust_score, balance)
                self._note_skip("size_zero")
                return None

            # 7. THE RISK GATE — this is what never ran on the live path before.
            signal_stub = {"token_address": token_addr, "token_symbol": symbol, "chain": chain}
            ok, reason = await self.risk_manager.should_take_trade(
                signal=signal_stub, safety_check=safety, trust_score=trust_score,
                position_size_usd=position_size,
            )
            if not ok:
                logger.info("SKIP %s: %s", symbol, reason)
                # reason has no guaranteed shape; a None here would raise inside the
                # handler and be swallowed by the catch-all, hiding the real rejection.
                self._note_skip(str(reason or "risk_gate").split("(")[0].strip()[:40]
                                or "risk_gate")
                return None

            # 8. Record provenance
            trader_row = await self.db.get_or_create_trader(
                telegram_user_id=handle, username=handle,
                display_name=f"FOMO: @{handle}", channel_id="fomo.family",
            )
            signal_id = await self.db.add_signal(
                trader_id=trader_row["id"], message_id=0, channel_id="fomo.family",
                token_address=token_addr, token_symbol=symbol, chain=chain, action="BUY",
                entry_price=entry_price, is_honeypot=False, liquidity_usd=liquidity,
                raw_message=(
                    f"copy @{handle} (score {trust_score:.1f}, edge {buy.get('trader_roi_pct', 0):.2f}%) "
                    f"bought {symbol}; whale size ${buy.get('whale_cost_usd', 0):.0f}, "
                    f"signal age {buy.get('age_seconds', 0):.0f}s"
                ),
            )

            sl_price = self.risk_manager.get_stop_loss_price(entry_price, trust_score)
            tp_price = self.risk_manager.get_take_profit_price(entry_price, trust_score)

            # 9. Execute
            trade_id = await self.paper_trader.open_position(
                signal_id=signal_id, trader_id=trader_row["id"], token_address=token_addr,
                token_symbol=symbol, chain=chain, entry_price=entry_price,
                position_size_usd=position_size, stop_loss_price=sl_price,
                take_profit_price=tp_price, trader_handle=handle,
                whale_entry_usd=float(buy.get("whale_cost_usd") or 0.0),
            )
            if not trade_id:
                self._note_skip("execution_failed")
                return None

            self._traded_tokens[token_addr] = time.monotonic()

            trade = next((t for t in await self.db.get_open_trades() if t["id"] == trade_id), None)
            fill_price = float(trade.get("entry_price")) if trade else entry_price
            actual_size = float(trade.get("position_size_usd")) if trade else position_size
            tx_hash = trade.get("tx_hash") if trade else None

            sl_pct = (float(trade["stop_loss_price"]) - fill_price) / fill_price * 100 if trade else 0.0

            logger.info(
                "COPY #%d: %s from @%s | fill $%.10f | size $%.2f | SL %.1f%% | trust %.1f%s",
                trade_id, symbol, handle, fill_price, actual_size, sl_pct, trust_score,
                f" | {tx_hash[:12]}..." if tx_hash else " (paper)",
            )

            return {
                "action": "TRADE_OPENED",
                "trade_id": trade_id,
                "token_symbol": symbol,
                "token_address": token_addr,
                "chain": chain,
                "entry_price": fill_price,
                "position_size": actual_size,
                "trust_score": trust_score,
                "trader_name": f"FOMO: @{handle}",
                "trader_handle": handle,
                "is_convergence": bool(others),
                "convergence_traders": others,
                "tx_hash": tx_hash,
                "is_live": bool(trade.get("is_live")) if trade else False,
                "sl_pct": sl_pct,
                "stop_loss": float(trade["stop_loss_price"]) if trade else sl_price,
                "liquidity_usd": liquidity,
                "whale_cost_usd": buy.get("whale_cost_usd", 0),
                "signal_age_seconds": buy.get("age_seconds", 0),
                "details": (
                    f"Copied @{handle}\n"
                    f"Quality score: {trust_score:.1f} (edge {buy.get('trader_roi_pct', 0):.2f}%)\n"
                    f"Whale position: ${buy.get('whale_cost_usd', 0):,.0f}, "
                    f"opened {buy.get('age_seconds', 0):.0f}s ago\n"
                    f"Fill: ${fill_price:.10f} | Size: ${actual_size:.2f} | SL: {sl_pct:.1f}%"
                ),
            }

        except Exception as e:
            # Record it as a skip REASON, not just a log line. A deterministic throw here
            # killed 47 consecutive signals while the diagnostic reported nothing at all,
            # because only explicit _note_skip calls were ever counted.
            detail = f"EXCEPTION {type(e).__name__}: {str(e)[:70]}"
            self._note_skip(detail)
            logger.error("Copy trade error for %s: %s", token_addr[:12], e, exc_info=True)

            # The first one is worth waking the operator for: if the final step throws
            # once it will throw every time, and every signal is being lost meanwhile.
            if not self._copy_exception_alerted:
                self._copy_exception_alerted = True
                if self._notify_fn:
                    try:
                        await self._notify_fn({
                            "action": "COPY_FAILURE",
                            "token_symbol": symbol if "symbol" in dir() else token_addr[:10],
                            "details": (
                                f"The copy step threw and every signal is being lost.\n\n"
                                f"<code>{type(e).__name__}: {str(e)[:300]}</code>"
                            ),
                        })
                    except Exception:
                        pass
            return None

    # ──────────────────────────────────────────────
    #  Stats
    # ──────────────────────────────────────────────

    async def copyable_trader_count(self) -> int:
        """How many traders we may copy right now. The honest total, not a display slice."""
        return len(await self.copyable_traders(limit=0))

    async def copyable_traders(self, limit: int = 8) -> list[dict]:
        """
        Who the bot is allowed to copy at this moment, best first.

        /status reported 258 alerts and 0 trades with no way to tell whether the problem
        was the feed, the gates, or an empty trader list. This is the answer to that.
        """
        out = []
        if not settings.SCOUT_ENABLED:
            return out
        try:
            rows = await self.db.get_scouted_traders(
                min_closes=settings.MIN_OBSERVED_SELLS, limit=500)
        except Exception:
            return out
        for r in rows:
            t = await self._scout_trader(r["handle"])
            if t:
                out.append(t)
        out.sort(key=lambda t: -t["score"])
        # limit=0 means "all of them" — callers that report a COUNT must not be handed a
        # truncated list, which is how the watchdog came to report 5 when there were ~50.
        return out if limit <= 0 else out[:limit]

    def get_stats(self) -> dict:
        return {
            "scan_count": self._scan_count,
            "elite_traders": len(self._elite_traders),
            "tokens_traded": len(self._traded_tokens),
            "trades_seen": len(self._known_trades),
            "ws_connected": self._ws_connected,
            "ws_delivering_fresh": self._ws_delivering_fresh(),
            "funnel": dict(sorted(self._funnel.items())),
            "price_sources": dict(getattr(self.market_data, "source_stats", {}) or {}),
            "ws_fresh_frames": self._ws_fresh_frames,
            "ws_stale_frames": self._ws_stale_frames,
            "last_skips": dict(self._skip_reasons),
            "skip_totals": dict(sorted(self._skip_totals.items(),
                                       key=lambda kv: -kv[1])[:14]),
            "api_key_set": bool(FOMO_API_KEY),
            "signal_source": "alerts" if settings.USE_ALERT_FEED else "trader_positions",
            "alerts_seen": len(self._seen_alerts),
            "last_candidates": self._last_alert_count,
            "mirror_sells": settings.MIRROR_WHALE_SELLS,
            "alert_rest_polls": self._alert_polls,
            "credits_today": f"{self._credits_spent}/{settings.DAILY_CREDIT_BUDGET}",
            "traders_resolved_cached": len(self._resolved_cache),
            "handles_seen": len(self._handle_sightings),
            "scout_closes_observed": self._scout_observations,
            "scout_enabled": settings.SCOUT_ENABLED,
            "allow_unverified": settings.ALLOW_UNVERIFIED_TRADERS,
            "resolutions_today": f"{self._resolutions_today}/{settings.MAX_TRADER_RESOLUTIONS_PER_DAY}",
        }
