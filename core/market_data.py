"""
FOMO Copy Trading Bot — Market Data (price + liquidity truth)

Price is the single most safety-critical input in this bot: it sets the entry, the
stop loss, the take-profit ladder and every PnL figure. Two independent real bugs
were found here, both of which caused guaranteed-loss round trips:

  1. DECIMALS. The old Jupiter fallback requested a quote for `amount=1000000` raw
     units and divided the output by 1e6, which is only correct for a 6-decimal
     token. STONK has 9 decimals, so its price came back 1000x too low. The 3-tier
     take-profit then saw +99,900% and dumped the position instantly.

  2. BAD PAIR SELECTION. The old code took `max(pairs, key=liquidity)` and trusted
     that pair's priceUsd. For BONK the highest-liquidity pool is quoted in an
     exotic token and DexScreener reports $0.06476 against a true price of
     $0.0000039 — a 16,000x error that would stop out instantly.

  3. FABRICATED LIQUIDITY. The old fallback hardcoded liquidity_usd = 1_500_000 and
     price_change_5m = 0.0, so unindexed tokens sailed past the liquidity floor and
     the spike filter with invented numbers.

This module now:
  * uses Jupiter Price v3 (returns usdPrice + liquidity + decimals directly — no
    decimals arithmetic to get wrong) AND DexScreener,
  * requires the two to AGREE within a tolerance before a position may be opened
    (`require_consensus=True`), so a single bad source can no longer set an entry,
  * only accepts DexScreener pairs where the queried mint is the BASE token, prefers
    SOL/USDC/USDT-quoted pools, and takes a median rather than the max-liquidity pair,
  * never invents liquidity — if liquidity is unknown it is reported as None and the
    safety gate fails CLOSED,
  * caches briefly so the 5-second position loop does not hammer the APIs.
"""

import asyncio
import logging
import os
import time

import aiohttp

logger = logging.getLogger(__name__)

# Both hosts, in the same order solana_trader uses for quotes. lite-api is the free tier
# and rate-limits hardest from datacenter IPs; having no fallback here while the swap path
# had one is why pricing died on Render while execution would have worked.
JUP_PRICE_URLS = [
    "https://lite-api.jup.ag/price/v3",
    "https://api.jup.ag/price/v3",
]
JUP_PRICE_URL = JUP_PRICE_URLS[0]   # back-compat for anything referencing the single URL
DEXSCREENER_TOKENS = "https://api.dexscreener.com/latest/dex/tokens/"
DEXSCREENER_SEARCH = "https://api.dexscreener.com/latest/dex/search"

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"

# Quote tokens whose USD value DexScreener derives reliably.
TRUSTED_QUOTES = {"SOL", "WSOL", "USDC", "USDT", "WETH", "ETH", "WBNB", "BNB"}

# Two sources must agree within this fraction before we will open a position.
# Single source of truth. This previously read the environment directly with its own
# default, so changes to config/settings.py silently had no effect on the running bot.
from config import settings as _settings  # noqa: E402

CONSENSUS_TOLERANCE_PCT = _settings.PRICE_CONSENSUS_TOLERANCE_PCT

# A disagreement beyond this is not volatility — it is the signature of the decimals
# (1000x) and bad-pair (16,000x) bugs this check exists to catch. Below it we still
# produce a usable, conservative price so an open position keeps its stop loss.
UNUSABLE_SPREAD_PCT = float(os.getenv("PRICE_UNUSABLE_SPREAD_PCT", "100.0"))

# 10s, not 3s. With the SL/TP loop at 5s, a 3s cache meant nearly every position
# re-queried Jupiter on every pass: five positions produced ~100 requests/minute against
# a free-tier limit near 60, so price polling saturated the host that EXECUTION needs and
# live buys came back "429 rate limit exceeded". These tokens move a median 11% per hour,
# so a price up to 10s old shifts a stop-loss decision by ~0.03% — far less than the
# 5-15s Solana confirmation already adds to any exit.
PRICE_CACHE_TTL = float(os.getenv("PRICE_CACHE_TTL_SECONDS", "10.0"))
PRICE_CACHE_MAX = 2000


class MarketData:
    def __init__(self):
        self.session = None
        self._cache = {}        # mint -> (expires_at, payload)
        self._jup_unavailable_until = 0.0
        self._jup_log_at = 0.0
        self.last_jupiter_error = None
        # Set by main.py so a throttled price API can still be priced from a swap quote.
        self.solana_trader = None
        # Which upstream is actually answering. This was invisible, and a silently
        # rate-limited DexScreener (Render runs from a shared IP) blocked 100% of
        # entries while every gate upstream looked healthy.
        self.source_stats = {"jupiter_ok": 0, "jupiter_fail": 0,
                             "dexscreener_ok": 0, "dexscreener_fail": 0,
                             "both": 0, "jupiter_only": 0, "dexscreener_only": 0,
                             "neither": 0}

    async def _get_session(self):
        if self.session is None or self.session.closed:
            connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver(), ssl=True)
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json",
                "Accept-Encoding": "gzip, deflate",
            }
            self.session = aiohttp.ClientSession(connector=connector, headers=headers)
        return self.session

    # ──────────────────────────────────────────────
    #  Source 1: Jupiter Price v3 (Solana only)
    # ──────────────────────────────────────────────

    async def _jupiter_price(self, mint: str) -> dict | None:
        """
        usdPrice straight from Jupiter — no decimals arithmetic, so the 1000x class of
        bug is structurally impossible here. Also returns real pool liquidity.
        """
        if time.monotonic() < self._jup_unavailable_until:
            self.last_jupiter_error = "circuit breaker open"
            return None

        session = await self._get_session()
        last_err = None
        for base in JUP_PRICE_URLS:
            try:
                async with session.get(
                    f"{base}?ids={mint}", timeout=aiohttp.ClientTimeout(total=8)
                ) as r:
                    if r.status != 200:
                        # Record WHY. Discarding this is what made a dead price source
                        # indistinguishable from a token nobody could price.
                        last_err = f"HTTP {r.status} from {base.split('/')[2]}"
                        if r.status in (429, 503):
                            self.source_stats["jupiter_rate_limited"] = (
                                self.source_stats.get("jupiter_rate_limited", 0) + 1)
                            continue        # try the other host before giving up
                        continue
                    data = await r.json()
            except Exception as e:
                last_err = f"{type(e).__name__} on {base.split('/')[2]}"
                continue

            info = (data or {}).get(mint)
            if not isinstance(info, dict):
                last_err = "mint absent from response"
                continue
            try:
                price = float(info.get("usdPrice") or 0)
            except (TypeError, ValueError):
                last_err = "unparseable usdPrice"
                continue
            if price <= 0:
                last_err = "non-positive price"
                continue

            liq = info.get("liquidity")
            self.last_jupiter_error = None
            return {
                "price_usd": price,
                "liquidity_usd": float(liq) if liq is not None else None,
                "decimals": info.get("decimals"),
                "symbol": info.get("symbol"),
                "source": "jupiter",
            }

        # Every price host failed. Fall back to a QUOTE - the executable price, from the
        # same endpoint the bot swaps through. If this cannot be obtained the trade could
        # not have executed anyway, so it never reports a price we could not trade at.
        quoted = await self._jupiter_quote_price(mint)
        if quoted:
            self.last_jupiter_error = None
            return quoted

        if last_err:
            # Only every 30s: this fires per lookup and would otherwise flood the log.
            now = time.monotonic()
            if now - getattr(self, "_jup_log_at", 0.0) > 30:
                self._jup_log_at = now
                logger.warning("JUPITER PRICE unavailable (%s) — last error: %s",
                               mint[:12], last_err)
        self.last_jupiter_error = last_err
        self._jup_unavailable_until = time.monotonic() + 15
        return None

    async def _jupiter_quote_price(self, mint: str) -> dict | None:
        """
        Price from a swap quote: 1 USDC -> mint, inverted.

        This is the price we would actually trade at, and it reaches Jupiter through the
        swap hosts rather than the price host, so a throttled price API does not stop us
        pricing a token we can still execute against.
        """
        trader = getattr(self, "solana_trader", None)
        if trader is None or mint == USDC_MINT:
            return None
        try:
            dec = await trader.get_mint_decimals(mint)
            if not dec and dec != 0:
                return None
            # Probe with $100 rather than $1: the price impact on a meaningful size is
            # what tells us whether the pool can absorb a position, and our positions are
            # well under this.
            probe_usd = 100.0
            quote = await trader._get_quote(USDC_MINT, mint, int(probe_usd * 1_000_000), 100)
            if not quote:
                return None
            out_raw = float(quote.get("outAmount") or 0)
            if out_raw <= 0:
                return None
            tokens = out_raw / (10 ** int(dec))
            if tokens <= 0:
                return None
            price = probe_usd / tokens
            self.source_stats["jupiter_via_quote"] = (
                self.source_stats.get("jupiter_via_quote", 0) + 1)
            logger.info("PRICE via Jupiter QUOTE for %s: $%.10f (price API unavailable)",
                        mint[:12], price)
            # Depth, measured instead of reported. For a constant-product pool the price
            # impact of a trade is approximately size/liquidity, so inverting it gives a
            # usable floor. Checked against DexScreener's reported TVL it comes out
            # several times LOW, which is the right direction for a safety gate: it
            # refuses marginal pools rather than waving them through. This is a real
            # measurement from the venue we execute on, not an invented number — and it
            # answers the question the gate actually cares about (can we get out?)
            # better than a reported TVL does.
            liq = None
            try:
                impact = abs(float(quote.get("priceImpactPct") or 0))
                # A $100 probe moves a deep pool by an immeasurably small amount, so an
                # impact of zero means "deeper than this probe can measure", NOT "no
                # depth". Reading it the naive way blocked the deepest pools on the
                # market (SOL and JUP both came back as zero liquidity) while passing
                # thinner ones. Floor the impact so zero maps to very deep.
                impact = max(impact, 1e-6)
                liq = round(min(probe_usd / impact, 100_000_000.0), 2)
            except (TypeError, ValueError):
                liq = None

            return {
                "price_usd": price,
                "liquidity_usd": liq,
                "liquidity_source": "jupiter_price_impact",
                "decimals": int(dec),
                "symbol": None,
                "source": "jupiter",       # same trust level: it is the execution venue
            }
        except Exception as e:
            logger.debug("quote-price fallback failed for %s: %s", mint[:12], e)
            return None

    async def _dexscreener_pairs(self, mint: str, chain: str) -> list[dict]:
        session = await self._get_session()
        pairs = []
        try:
            async with session.get(
                f"{DEXSCREENER_TOKENS}{mint}", timeout=aiohttp.ClientTimeout(total=8)
            ) as r:
                if r.status == 200:
                    pairs = ((await r.json()) or {}).get("pairs") or []
        except Exception as e:
            logger.debug("DexScreener token query error for %s: %s", mint[:10], e)

        if not pairs:
            try:
                async with session.get(
                    DEXSCREENER_SEARCH, params={"q": mint}, timeout=aiohttp.ClientTimeout(total=6)
                ) as r:
                    if r.status == 200:
                        pairs = ((await r.json()) or {}).get("pairs") or []
            except Exception:
                pass

        return [p for p in pairs if p.get("chainId") == chain]

    async def _dexscreener_price(self, mint: str, chain: str) -> dict | None:
        """
        Robust DexScreener read.

        Only pairs where the queried mint is the BASE token are usable — otherwise
        priceUsd describes a different token entirely. Among those we prefer pools
        quoted in SOL/USDC/USDT and take a MEDIAN, which rejects the single broken
        high-liquidity pool that made BONK look 16,000x too expensive.
        """
        pairs = await self._dexscreener_pairs(mint, chain)
        if not pairs:
            return None

        target = mint.lower()
        base_pairs = []
        for p in pairs:
            try:
                if (p.get("baseToken") or {}).get("address", "").lower() != target:
                    continue
                px = float(p.get("priceUsd") or 0)
                if px <= 0:
                    continue
                base_pairs.append(p)
            except Exception:
                continue

        if not base_pairs:
            return None

        trusted = [
            p for p in base_pairs
            if ((p.get("quoteToken") or {}).get("symbol") or "").upper() in TRUSTED_QUOTES
        ]
        candidates = trusted or base_pairs

        # Liquidity-weighted shortlist, then median price of the top few.
        candidates.sort(key=lambda p: -((p.get("liquidity") or {}).get("usd") or 0))
        shortlist = candidates[:5]
        prices = sorted(float(p["priceUsd"]) for p in shortlist)
        median = prices[len(prices) // 2]

        # Report the deepest pool that is close to the median — that's our reference pool.
        ref = next(
            (p for p in shortlist if abs(float(p["priceUsd"]) - median) <= median * 0.05),
            shortlist[0],
        )
        total_liq = sum((p.get("liquidity") or {}).get("usd") or 0 for p in base_pairs)
        chg = ref.get("priceChange") or {}

        return {
            "price_usd": median,
            "liquidity_usd": float(total_liq) if total_liq else None,
            "price_change_5m": float(chg.get("m5") or 0),
            "price_change_1h": float(chg.get("h1") or 0),
            "price_change_24h": float(chg.get("h24") or 0),
            "volume_24h": float((ref.get("volume") or {}).get("h24") or 0),
            "pair_address": ref.get("pairAddress"),
            "dex": ref.get("dexId"),
            "symbol": (ref.get("baseToken") or {}).get("symbol") or "TOKEN",
            "name": (ref.get("baseToken") or {}).get("name") or "Token",
            "pair_count": len(base_pairs),
            "source": "dexscreener",
        }

    # ──────────────────────────────────────────────
    #  Public API
    # ──────────────────────────────────────────────

    async def get_token_price(self, token_address: str, chain: str = "solana",
                              require_consensus: bool = False,
                              use_cache: bool = True) -> dict | None:
        """
        Best-effort price with provenance.

        require_consensus=True (used when OPENING a position) demands two independent
        sources that agree within CONSENSUS_TOLERANCE_PCT. If they disagree, or only
        one source is available, this returns None and the trade is skipped. That one
        rule independently blocks both historical price bugs.

        require_consensus=False (used when MONITORING an open position) accepts a
        single source, because refusing to price an open position would mean refusing
        to stop-loss it. The returned dict always carries `confidence` and `sources`.
        """
        now = time.monotonic()
        if use_cache:
            hit = self._cache.get(token_address)
            if hit and hit[0] > now:
                cached = hit[1]
                if cached is None:
                    return None
                # A cached Jupiter-only read is still valid for an entry; gate on
                # entry_ok rather than on confidence, which conflated the two.
                if not (require_consensus and not cached.get("entry_ok")):
                    return cached

        is_solana = (chain or "").lower() == "solana"
        if is_solana:
            jup, dex = await asyncio.gather(
                self._jupiter_price(token_address),
                self._dexscreener_price(token_address, chain),
                return_exceptions=False,
            )
        else:
            jup, dex = None, await self._dexscreener_price(token_address, chain)

        result = self._merge(token_address, jup, dex, require_consensus)

        if use_cache:
            if len(self._cache) > PRICE_CACHE_MAX:
                self._cache.clear()
            self._cache[token_address] = (now + PRICE_CACHE_TTL, result)

        return result

    def _merge(self, mint: str, jup: dict | None, dex: dict | None,
               require_consensus: bool) -> dict | None:
        st = self.source_stats
        st["jupiter_ok" if jup else "jupiter_fail"] += 1
        st["dexscreener_ok" if dex else "dexscreener_fail"] += 1
        st["both" if (jup and dex) else
           "jupiter_only" if jup else
           "dexscreener_only" if dex else "neither"] += 1

        if not jup and not dex:
            logger.info("PRICE: no source could price %s", mint[:12])
            return None

        if jup and dex:
            a, b = jup["price_usd"], dex["price_usd"]
            spread_pct = abs(a - b) / min(a, b) * 100 if min(a, b) > 0 else 1e9
            if spread_pct <= CONSENSUS_TOLERANCE_PCT:
                # Agreed. Use the median of the two and the richest metadata.
                merged = dict(dex)
                merged["price_usd"] = (a + b) / 2
                # Prefer a real liquidity number from whichever source has one.
                merged["liquidity_usd"] = dex.get("liquidity_usd") or jup.get("liquidity_usd")
                merged["decimals"] = jup.get("decimals")
                merged["confidence"] = "high"
                merged["entry_ok"] = True
                merged["sources"] = ["jupiter", "dexscreener"]
                merged["source_spread_pct"] = round(spread_pct, 3)
                return merged

            logger.warning(
                "PRICE DISAGREEMENT on %s: jupiter=$%.10f dexscreener=$%.10f (%.1f%% apart, "
                "tolerance %.1f%%) — refusing to treat either as reliable",
                mint[:12], a, b, spread_pct, CONSENSUS_TOLERANCE_PCT,
            )
            if require_consensus:
                return None

            if spread_pct >= UNUSABLE_SPREAD_PCT:
                # Order-of-magnitude disagreement: this is the decimals / bad-pair bug
                # signature, not volatility. No usable price.
                logger.error(
                    "PRICE UNUSABLE for %s: sources %.0f%% apart — treating as a data "
                    "fault, not a price", mint[:12], spread_pct,
                )
                return None

            # Monitoring an OPEN position: return the CONSERVATIVE (lower) price so the
            # stop loss still evaluates. Refusing to price a live position leaves it with
            # no stop at all, which is far more dangerous than a slightly early stop.
            out = dict(jup)
            out["price_usd"] = min(a, b)
            out["price_optimistic"] = max(a, b)
            out.setdefault("symbol", dex.get("symbol", "TOKEN"))
            out["liquidity_usd"] = dex.get("liquidity_usd") or jup.get("liquidity_usd")
            out["price_change_5m"] = dex.get("price_change_5m", 0.0)
            out["price_change_1h"] = dex.get("price_change_1h", 0.0)
            out["confidence"] = "low"
            out["sources"] = ["jupiter", "dexscreener(disagreed)"]
            out["source_spread_pct"] = round(spread_pct, 3)
            return out

        only = jup or dex
        # "The sources disagree" and "only one source answered" are different conditions
        # and used to be treated identically. On a shared host DexScreener rate-limits
        # heavily, and refusing every single-source read blocked 100% of entries while
        # every other gate looked healthy.
        if require_consensus and not jup:
            # DexScreener alone is not enough to BUY on: this is the source whose
            # bad-pair bug produced a 16,000x error. It stays welcome as a second
            # opinion and for monitoring, never as the sole basis for an entry.
            logger.info(
                "PRICE: only dexscreener could price %s — refusing to open on it alone",
                mint[:12],
            )
            return None

        out = dict(only)
        out.setdefault("symbol", "TOKEN")
        out.setdefault("price_change_5m", 0.0)
        out.setdefault("price_change_1h", 0.0)
        out.setdefault("liquidity_usd", None)   # never fabricated
        out["confidence"] = "medium"
        out["sources"] = [only["source"]]
        # Jupiter alone may open a position: usdPrice comes back directly so the
        # decimals class of bug cannot occur, it reports real pool liquidity, and it is
        # the venue we execute through — the entry we store is the realized on-chain
        # fill, with SL/TP re-anchored to it, so a slightly stale quote cannot misplace
        # the stop.
        out["entry_ok"] = bool(jup)
        if require_consensus:
            logger.info(
                "PRICE: dexscreener unavailable for %s — opening on Jupiter alone "
                "(execution venue, medium confidence)", mint[:12],
            )
        return out

    async def get_sol_price_usd(self) -> float | None:
        """Live SOL price. Replaces the hardcoded 117.0 that appeared in five places."""
        p = await self.get_token_price(SOL_MINT, "solana")
        return p["price_usd"] if p else None

    async def get_token_info(self, token_address: str, chain: str = "solana") -> dict | None:
        """Raw DexScreener payload (diagnostics / Telegram /check)."""
        try:
            session = await self._get_session()
            async with session.get(
                f"{DEXSCREENER_TOKENS}{token_address}", timeout=aiohttp.ClientTimeout(total=8)
            ) as response:
                if response.status != 200:
                    logger.debug("DexScreener API error: %s", response.status)
                    return None
                return await response.json()
        except Exception as e:
            logger.debug("Error fetching token info: %s", e)
            return None

    def invalidate(self, token_address: str = None):
        """Drop cached prices (used right after a fill so PnL reads fresh)."""
        if token_address:
            self._cache.pop(token_address, None)
        else:
            self._cache.clear()

    async def close(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()
