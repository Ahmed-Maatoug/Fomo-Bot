"""
FOMO Copy Trading Bot — Solana Live DEX Execution Engine

Executes real on-chain swaps via Jupiter Aggregator.

Correctness guarantees this module now provides (none of which existed before):
  * TRUE confirmation — every transaction is polled with getSignatureStatuses until it
    is confirmed or its blockhash expires. A failed/dropped tx NEVER reports success.
  * REALIZED fills — the amount bought/sold is read back from the transaction's
    on-chain pre/post token balances, never from the Jupiter quote estimate.
  * EXACT gas pre-flight — base fee + priority fee + ATA rent + the system account
    rent-exempt floor are all accounted for before a swap is attempted.
  * AUTOMATIC gas top-up — swaps a little USDC into SOL when SOL runs low, so the
    wallet can never strand itself unable to open an ATA (the bug that silently
    blocked every new-token buy).
  * RENT RECLAIM — closes empty token accounts and recovers their locked rent.
  * CAPPED priority fees with escalation only on expiry. Measured on mainnet: Jupiter's
    "auto" tip costs ~99,999 lamports ($0.013/leg, ~0.7% round trip on a $3.75 position)
    while priorityLevel=medium with a 25k cap costs ~19,999 ($0.003/leg, ~0.16%). We
    start cheap and retry once at a high tip only if a transaction actually expires.
"""

import asyncio
import base64
import logging
import os
import time

import aiohttp
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

logger = logging.getLogger("FOMO.SolanaLive")

# Jupiter's own hosts only. public.jupiterapi.com was removed 2026-10-04: it is a
# third-party proxy that injects a 20 bps platform fee into its quotes, and Jupiter's
# /swap endpoint then refuses to build the transaction ("feeAccount is required for swap
# with platformFee"), so every fallback to it lost the trade outright — and had it
# succeeded we would have been paying ~0.4% round trip to a proxy for nothing.
JUPITER_API_URLS = [
    "https://lite-api.jup.ag/swap/v1",
    "https://api.jup.ag/swap/v1",
]

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"

# Order matters: the first two are verified 2026-10-03 to serve getTokenAccountsByOwner
# with a mint filter, which is how the USDC balance is read. publicnode answers getBalance
# correctly but returns JSON-RPC error -32602 for that token query, so it sits last and is
# only reached when the others are unavailable.
DEFAULT_RPCS = [
    "https://api.mainnet-beta.solana.com",
    "https://api.mainnet.solana.com",
    "https://solana-rpc.publicnode.com",
]

# Once an endpoint 429s, stop hammering it for this long. Render's shared egress IPs are
# aggressively rate-limited by the public Solana RPC, which on the first live deploy
# produced cascading failures — including a balance read of 0 that zeroed the book.
RPC_COOLDOWN_AFTER_429_SEC = 30.0
# Collapse duplicate reads inside a single reconcile/keeper pass.
RPC_READ_CACHE_TTL = 3.0

# Measured live on mainnet 2026-10-02 (verified via getMinimumBalanceForRentExemption).
# Re-queried at runtime and cached; these are only the fallbacks.
FALLBACK_ATA_RENT_LAMPORTS = 1_488_440      # 165-byte SPL token account
FALLBACK_SYSTEM_RENT_LAMPORTS = 650_240     # 0-byte system account floor
BASE_FEE_LAMPORTS = 5_000

# Priority fee policy. Measured 2026-10-02 against lite-api.jup.ag:
#   "auto"            -> 99,999 lamports  ($0.0129/leg)
#   medium / 25k cap  -> 19,999 lamports  ($0.0031/leg)   <- default
#   veryHigh / 150k   -> used only to retry a transaction that expired unconfirmed
PRIORITY_LEVEL_NORMAL = "medium"
PRIORITY_FEE_CAP_NORMAL = int(os.getenv("PRIORITY_FEE_CAP_LAMPORTS", "25000"))
PRIORITY_LEVEL_URGENT = "veryHigh"
PRIORITY_FEE_CAP_URGENT = int(os.getenv("PRIORITY_FEE_CAP_URGENT_LAMPORTS", "150000"))

# Worst case we must be able to cover when pre-flighting gas.
PRIORITY_FEE_CEILING_LAMPORTS = PRIORITY_FEE_CAP_URGENT

# SPL Token instruction discriminator for CloseAccount
IX_CLOSE_ACCOUNT = 9


def derive_ata(wallet_address: str, token_mint: str, program: str = TOKEN_PROGRAM) -> str:
    """Derive an Associated Token Account address for either token program."""
    try:
        seeds = [
            bytes(Pubkey.from_string(wallet_address.strip())),
            bytes(Pubkey.from_string(program)),
            bytes(Pubkey.from_string(token_mint.strip())),
        ]
        ata, _ = Pubkey.find_program_address(seeds, Pubkey.from_string(ATA_PROGRAM))
        return str(ata)
    except Exception as e:
        logger.debug("Could not derive ATA for %s / %s: %s", wallet_address[:8], token_mint[:8], e)
        return ""


# Back-compat alias (older call sites / scripts import this name)
def get_associated_token_address(wallet_address: str, token_mint: str) -> str:
    return derive_ata(wallet_address, token_mint, TOKEN_PROGRAM)


class SolanaLiveTrader:
    """Real on-chain Solana execution with verified settlement."""

    def __init__(self, rpc_url: str = None):
        custom_rpc = os.getenv("SOLANA_RPC_URL", "").strip()
        rpc_list = []
        if rpc_url:
            rpc_list.append(rpc_url)
        if custom_rpc and custom_rpc not in rpc_list:
            rpc_list.append(custom_rpc)
        for r in DEFAULT_RPCS:
            if r not in rpc_list:
                rpc_list.append(r)
        self.rpc_urls = rpc_list
        self._session = None
        self._rent_cache = {}
        self._decimals_cache = {}
        self._last_swap_error = None
        self._last_quote_error = None
        self._last_quote_was_transport = False
        self._last_gas_topup_ts = 0.0
        self._last_reclaim_ts = 0.0
        self._rpc_cooldown = {}      # endpoint -> monotonic ts until which to skip it
        self._read_cache = {}        # (method, params) -> (expires_at, response)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver(), ssl=True)
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                    "User-Agent": "FOMO-Live-Bot/3.0",
                },
            )
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    # ──────────────────────────────────────────────
    #  RPC plumbing
    # ──────────────────────────────────────────────

    async def _rpc(self, method: str, params: list, timeout: float = 10.0) -> dict | None:
        """
        Single JSON-RPC call with multi-endpoint failover.

        Returns the full response dict (so callers can inspect "error"), or None when
        every endpoint failed to answer at all. A 429 is treated as a transport
        failure so we fail over instead of silently reporting a zero balance.
        """
        now = time.monotonic()

        # Short read cache: reconcile + gas keeper can ask the same question several
        # times within a second, which on a rate-limited host is self-inflicted damage.
        cacheable = method in ("getBalance", "getTokenAccountBalance",
                               "getTokenAccountsByOwner", "getAccountInfo")
        key = None
        if cacheable:
            key = (method, repr(params))
            hit = self._read_cache.get(key)
            if hit and hit[0] > now:
                return hit[1]

        session = await self._get_session()
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        last_err = None
        last_error_body = None
        skipped_cooling = 0

        # If every endpoint is cooling down, trying none of them guarantees failure.
        # Attempt the one whose cooldown expires soonest anyway: the downside is another
        # 429 (the state we are already in), the upside is a read that succeeds.
        all_cooling = all(self._rpc_cooldown.get(e, 0) > now for e in self.rpc_urls)
        forced = (min(self.rpc_urls, key=lambda e: self._rpc_cooldown.get(e, 0))
                  if all_cooling and self.rpc_urls else None)
        if forced:
            logger.info("Every RPC is cooling down; trying %s anyway for %s",
                        forced[:34], method)

        for endpoint in self.rpc_urls:
            if endpoint != forced and self._rpc_cooldown.get(endpoint, 0) > now:
                skipped_cooling += 1
                continue
            try:
                async with session.post(
                    endpoint, json=payload, timeout=aiohttp.ClientTimeout(total=timeout)
                ) as resp:
                    if resp.status == 429:
                        self._rpc_cooldown[endpoint] = now + RPC_COOLDOWN_AFTER_429_SEC
                        last_err = f"429 rate limited by {endpoint[:34]}"
                        logger.warning("RPC %s rate limited on %s — backing off %.0fs",
                                       endpoint[:34], method, RPC_COOLDOWN_AFTER_429_SEC)
                        continue
                    if resp.status != 200:
                        last_err = f"HTTP {resp.status} from {endpoint[:34]}"
                        continue
                    data = await resp.json()

                    # An HTTP 200 carrying a JSON-RPC error is a FAILED call, and
                    # returning it here stopped the failover dead. Measured: when
                    # endpoint #1 was in its 429 cooldown, #2 answered 200 with error
                    # -32602 (it does not support getTokenAccountsByOwner with a mint
                    # filter), _rpc returned that, and #3 — which answers correctly —
                    # was never tried. The balance read "failed", a live buy was
                    # refused, and the error was cached on top.
                    if isinstance(data, dict) and data.get("error") is not None:
                        last_err = (f"{endpoint[:34]}: rpc error "
                                    f"{str(data.get('error'))[:60]}")
                        last_error_body = data
                        continue

                    if cacheable and key:
                        if len(self._read_cache) > 500:
                            self._read_cache.clear()
                        self._read_cache[key] = (now + RPC_READ_CACHE_TTL, data)
                    return data
            except Exception as e:
                last_err = f"{endpoint[:34]}: {e}"
                logger.debug("RPC %s %s error: %s", endpoint[:34], method, e)

        if skipped_cooling and skipped_cooling == len(self.rpc_urls):
            logger.warning(
                "Every RPC is in rate-limit cooldown; %s skipped. Set SOLANA_RPC_URL to a "
                "dedicated endpoint (Helius/QuickNode) — shared hosts get throttled hard.",
                method,
            )
        elif last_err:
            logger.warning("All RPCs failed for %s (%s)", method, last_err)

        # Every endpoint has now been tried. Hand back the last error body if there was
        # one, so callers that inspect "error" still see it — but never cache it.
        return last_error_body

    async def get_min_rent(self, space: int) -> int:
        """Rent-exempt minimum for an account of `space` bytes (cached)."""
        if space in self._rent_cache:
            return self._rent_cache[space]
        d = await self._rpc("getMinimumBalanceForRentExemption", [space])
        val = (d or {}).get("result")
        if not isinstance(val, int):
            val = FALLBACK_ATA_RENT_LAMPORTS if space else FALLBACK_SYSTEM_RENT_LAMPORTS
        self._rent_cache[space] = val
        return val

    async def get_mint_decimals(self, mint: str) -> int | None:
        """
        Fetch a mint's decimals (cached). This is what the old price fallback assumed
        was always 6 — the bug that made every 9-decimal token's price 1000x wrong.
        Returns None if it genuinely cannot be determined, so callers can fail closed.
        """
        if mint in self._decimals_cache:
            return self._decimals_cache[mint]
        d = await self._rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        try:
            dec = d["result"]["value"]["data"]["parsed"]["info"]["decimals"]
            dec = int(dec)
        except Exception:
            dec = None
        if dec is not None:
            self._decimals_cache[mint] = dec
        return dec

    # ──────────────────────────────────────────────
    #  Balances
    # ──────────────────────────────────────────────

    async def get_sol_balance(self, pubkey_str: str) -> float | None:
        """
        Native SOL balance in SOL units.

        Returns None (not 0.0) when every RPC failed, so callers never mistake an
        outage for an empty wallet and halt trading on a lie.
        """
        d = await self._rpc("getBalance", [pubkey_str])
        if d is None or "error" in d:
            return None
        result = d.get("result")
        if isinstance(result, dict):
            return float(result.get("value", 0) or 0) / 1e9
        if isinstance(result, (int, float)):
            return float(result) / 1e9
        return None

    async def get_sol_balance_lamports(self, pubkey_str: str) -> int | None:
        sol = await self.get_sol_balance(pubkey_str)
        return None if sol is None else int(round(sol * 1e9))

    async def get_usdc_balance(self, pubkey_str: str) -> float | None:
        """
        USDC balance, or None when it genuinely could not be read.

        Returning 0.0 on an RPC outage is what wiped the portfolio book to $0 on the
        first live deploy: reconciliation believed the wallet was empty and "corrected"
        a perfectly good $93.70 book to zero.
        """
        tok = await self.get_token_balance(pubkey_str, USDC_MINT)
        if not tok.get("ok"):
            return None
        return float(tok.get("ui_amount", 0.0) or 0.0)

    async def get_token_balance(self, pubkey_str: str, token_mint: str) -> dict:
        """
        SPL token balance across the legacy ATA, the Token-2022 ATA, and the owner index.

        Returns {"ui_amount", "raw_amount", "decimals", "program", "ok"}.

        `ok` is the important field: it is False when NO rpc endpoint actually answered,
        which must never be confused with a genuine zero balance. A rate-limited RPC
        previously returned a clean 0.0 here, and callers treated that as fact — which
        zeroed the portfolio book and would have closed real positions as "phantom".
        A balance of 0 with ok=True means the wallet truly holds none.
        """
        answered = False

        for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            ata = derive_ata(pubkey_str, token_mint, program)
            if not ata:
                continue
            d = await self._rpc("getTokenAccountBalance", [ata], timeout=8.0)
            if d is None:
                continue                      # transport failure — tells us nothing
            # An "account not found" error IS a real answer: the ATA does not exist.
            answered = True
            if "error" not in d:
                val = (d.get("result") or {}).get("value")
                if isinstance(val, dict):
                    raw = int(val.get("amount", 0) or 0)
                    if raw > 0:
                        return {
                            "ui_amount": float(val.get("uiAmount") or 0.0),
                            "raw_amount": raw,
                            "decimals": int(val.get("decimals", 0) or 0),
                            "program": program,
                            "ok": True,
                        }

        # Fallback: ask the indexer across both programs
        for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            d = await self._rpc(
                "getTokenAccountsByOwner",
                [pubkey_str, {"mint": token_mint, "programId": program}, {"encoding": "jsonParsed"}],
                timeout=8.0,
            )
            if d is None or "error" in d:
                continue
            answered = True
            accounts = ((d.get("result") or {}).get("value")) or []
            for acc in accounts:
                try:
                    info = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
                    raw = int(info.get("amount", 0) or 0)
                    if raw > 0:
                        return {
                            "ui_amount": float(info.get("uiAmount") or 0.0),
                            "raw_amount": raw,
                            "decimals": int(info.get("decimals", 0) or 0),
                            "program": program,
                            "ok": True,
                        }
                except Exception:
                    continue

        if not answered:
            logger.warning(
                "Token balance for %s is UNKNOWN — every RPC failed. Reporting ok=False "
                "so callers do not mistake an outage for an empty wallet.", token_mint[:12],
            )
        return {"ui_amount": 0.0, "raw_amount": 0, "decimals": 0,
                "program": None, "ok": answered}

    async def ata_exists(self, pubkey_str: str, token_mint: str) -> bool:
        """True if the wallet already has a token account for this mint (either program)."""
        for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            ata = derive_ata(pubkey_str, token_mint, program)
            if not ata:
                continue
            d = await self._rpc("getAccountInfo", [ata, {"encoding": "base64"}], timeout=8.0)
            if d and "error" not in d and (d.get("result") or {}).get("value"):
                return True
        return False

    # ──────────────────────────────────────────────
    #  Gas accounting — the blocker that silently killed every new-token buy
    # ──────────────────────────────────────────────

    async def gas_requirement_lamports(self, owner: str, token_mint: str) -> dict:
        """
        Exactly what this swap needs in native SOL, and what is actually spendable.

        The old code checked `sol_bal < 0.0015` and let the network reject everything
        else. The real requirement includes the system account's own rent-exempt
        floor, which is NOT spendable, plus ATA rent when the mint is new.
        """
        sys_floor = await self.get_min_rent(0)
        ata_rent = await self.get_min_rent(165)
        have = await self.get_sol_balance_lamports(owner)
        if have is None:
            return {"ok": False, "reason": "Could not read SOL balance (all RPCs failed)"}

        needs_ata = not await self.ata_exists(owner, token_mint)
        required = BASE_FEE_LAMPORTS + PRIORITY_FEE_CEILING_LAMPORTS + (ata_rent if needs_ata else 0)
        spendable = max(0, have - sys_floor)

        return {
            "ok": spendable >= required,
            "have_lamports": have,
            "spendable_lamports": spendable,
            "required_lamports": required,
            "needs_ata": needs_ata,
            "ata_rent": ata_rent,
            "system_floor": sys_floor,
            "shortfall_lamports": max(0, required - spendable),
            "reason": (
                None
                if spendable >= required
                else (
                    f"Insufficient SOL for gas: {have / 1e9:.6f} SOL on chain, of which "
                    f"{sys_floor / 1e9:.6f} is the non-spendable system rent floor, leaving "
                    f"{spendable / 1e9:.6f} spendable. This swap needs {required / 1e9:.6f} SOL"
                    + (f" (including {ata_rent / 1e9:.6f} ATA rent for a new mint)" if needs_ata else "")
                    + f". Short by {(required - spendable) / 1e9:.6f} SOL."
                )
            ),
        }

    async def ensure_gas(self, private_key_b58: str, target_sol: float = None,
                         floor_sol: float = None, max_usdc: float = None) -> dict:
        """
        Keep native SOL above `floor_sol` by swapping a little USDC into SOL.

        Without this the wallet strands itself: it ends up holding only USDC and
        cannot pay the rent to open a token account, so every new-token buy fails
        on chain while the bot reports success.
        """
        target_sol = float(os.getenv("GAS_TARGET_SOL", "0.035")) if target_sol is None else target_sol
        floor_sol = float(os.getenv("GAS_FLOOR_SOL", "0.012")) if floor_sol is None else floor_sol
        max_usdc = float(os.getenv("GAS_TOPUP_MAX_USDC", "6.0")) if max_usdc is None else max_usdc

        try:
            keypair = Keypair.from_base58_string(private_key_b58)
            owner = str(keypair.pubkey())
        except Exception as e:
            return {"success": False, "error": f"Bad private key: {e}"}

        sol = await self.get_sol_balance(owner)
        if sol is None:
            return {"success": False, "error": "Could not read SOL balance", "skipped": True}
        if sol >= floor_sol:
            return {"success": True, "skipped": True, "sol_balance": sol}

        # Don't thrash: at most one top-up every 3 minutes
        if time.monotonic() - self._last_gas_topup_ts < 180:
            return {"success": False, "skipped": True, "error": "Gas top-up throttled", "sol_balance": sol}

        sol_price = await self.get_sol_price_usd() or 120.0
        need_sol = max(0.0, target_sol - sol)
        usdc_needed = round(min(max(need_sol * sol_price, 1.5), max_usdc), 2)

        usdc_bal = await self.get_usdc_balance(owner)
        if usdc_bal is None:
            return {"success": False, "error": "Could not read USDC balance (all RPCs failed)",
                    "skipped": True}
        if usdc_bal < usdc_needed:
            return {
                "success": False,
                "error": (
                    f"Cannot top up gas: need ~${usdc_needed:.2f} of USDC to buy SOL but wallet "
                    f"holds ${usdc_bal:.2f}. Send a little SOL to {owner} to unblock trading."
                ),
            }

        logger.warning(
            "GAS TOP-UP: SOL at %.6f (floor %.4f). Swapping $%.2f USDC -> SOL...",
            sol, floor_sol, usdc_needed,
        )
        self._last_gas_topup_ts = time.monotonic()

        res = await self._execute_swap(
            keypair=keypair,
            input_mint=USDC_MINT,
            output_mint=SOL_MINT,
            raw_amount=int(round(usdc_needed * 1e6)),
            slippage_bps=150,
            label="GAS TOP-UP",
        )
        if res.get("success"):
            new_sol = await self.get_sol_balance(owner)
            logger.info("GAS TOP-UP complete: SOL now %.6f", new_sol if new_sol is not None else -1)
            res["sol_balance"] = new_sol
        return res

    async def get_sol_price_usd(self) -> float | None:
        """SOL/USD from a Jupiter quote (1 SOL -> USDC). No hardcoded price anywhere."""
        quote = await self._get_quote(SOL_MINT, USDC_MINT, 1_000_000_000, 100)
        if not quote:
            return None
        try:
            out = float(quote.get("outAmount", 0) or 0)
            return out / 1e6 if out > 0 else None
        except Exception:
            return None

    # ──────────────────────────────────────────────
    #  Jupiter
    # ──────────────────────────────────────────────

    async def _get_quote(self, input_mint: str, output_mint: str, amount_raw: int,
                          slippage_bps: int = 250, dynamic_slippage: bool = False) -> dict | None:
        session = await self._get_session()
        transport_failures = 0
        no_route_hosts = 0
        self._last_quote_error = None
        self._last_quote_was_transport = False
        for base_url in JUPITER_API_URLS:
            url = (
                f"{base_url}/quote?inputMint={input_mint}&outputMint={output_mint}"
                f"&amount={amount_raw}&slippageBps={slippage_bps}"
            )
            if dynamic_slippage:
                url += "&dynamicSlippage=true"
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        q = await resp.json()
                        if q and q.get("outAmount"):
                            # A quote carrying a platformFee cannot be built into a swap
                            # without a feeAccount to pay it into, and we have no reason
                            # to pay one. Any proxy can inject this, so reject it at the
                            # source and try the next host rather than discovering it as
                            # an HTTP 400 at build time with the trade already gone.
                            if q.get("platformFee"):
                                logger.warning(
                                    "Jupiter quote from %s carries a platform fee (%s) — "
                                    "skipping that host",
                                    base_url.split("/")[2], q.get("platformFee"),
                                )
                                continue
                            q["_source"] = base_url
                            return q
                        # 200 with no outAmount means Jupiter looked and found nothing:
                        # a genuine routing answer, not a transport failure.
                        self._last_quote_error = (
                            f"no route from {base_url.split('/')[2]}")
                        no_route_hosts += 1
                    elif resp.status in (429, 503):
                        transport_failures += 1
                        self._last_quote_error = (
                            f"HTTP {resp.status} (rate limited) from "
                            f"{base_url.split('/')[2]}")
                        logger.warning("Jupiter quote rate limited by %s",
                                       base_url.split("/")[2])
                    else:
                        body = (await resp.text())[:200]
                        # Jupiter answers routing verdicts with HTTP 400 and an errorCode.
                        # Those are real answers, not transport failures — retrying a
                        # token Jupiter says is not tradable just wastes the signal.
                        routing_verdict = any(
                            code in body for code in (
                                "TOKEN_NOT_TRADABLE", "COULD_NOT_FIND_ANY_ROUTE",
                                "NO_ROUTES_FOUND", "CIRCULAR_ARBITRAGE_IS_DISABLED",
                            )
                        )
                        if routing_verdict:
                            no_route_hosts += 1
                            self._last_quote_error = (
                                f"{base_url.split('/')[2]} says not routable: {body[:90]}")
                            logger.info("Jupiter: %s", self._last_quote_error)
                        else:
                            transport_failures += 1
                            self._last_quote_error = (
                                f"HTTP {resp.status} from {base_url.split('/')[2]}: {body[:110]}")
                            logger.warning("Jupiter quote failed: %s", self._last_quote_error)
            except Exception as e:
                transport_failures += 1
                self._last_quote_error = f"{type(e).__name__} on {base_url.split('/')[2]}"
                logger.warning("Jupiter quote error: %s", self._last_quote_error)

        # Distinguish "this pair cannot be routed" from "we could not ask". Only the first
        # is a reason to give up on the token.
        self._last_quote_was_transport = transport_failures > 0 and no_route_hosts == 0
        return None

    async def _build_swap_tx(self, quote_resp: dict, user_pubkey: str,
                              urgent: bool = False) -> dict | None:
        """
        Ask Jupiter for the serialized swap.

        We cap the priority fee rather than using "auto" (4x cheaper, measured), and
        keep lastValidBlockHeight — which the old code fetched and threw away. Without
        it there is no way to distinguish "expired, never landed" from "landed".
        `urgent=True` is used only to retry a transaction that already expired.
        """
        session = await self._get_session()
        payload = {
            "quoteResponse": quote_resp,
            "userPublicKey": user_pubkey,
            "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": {
                "priorityLevelWithMaxLamports": {
                    "maxLamports": PRIORITY_FEE_CAP_URGENT if urgent else PRIORITY_FEE_CAP_NORMAL,
                    "priorityLevel": PRIORITY_LEVEL_URGENT if urgent else PRIORITY_LEVEL_NORMAL,
                }
            },
        }
        # Prefer the host that produced the quote so the quote is never cross-posted.
        hosts = [quote_resp.get("_source")] if quote_resp.get("_source") else []
        hosts += [h for h in JUPITER_API_URLS if h != quote_resp.get("_source")]

        # Two passes: every host once, then once more after a pause. The swap build was
        # the only step in the chain with no retry — the quote retries and the RPC fails
        # over — so a single 429 threw away a trade whose quote was already in hand and
        # whose capital was already reserved.
        attempts = [(h, 0.0) for h in hosts if h] + [(h, 2.5) for h in hosts if h]
        for base_url, wait in attempts:
            if wait:
                await asyncio.sleep(wait)
            try:
                async with session.post(
                    f"{base_url}/swap", json=payload, timeout=aiohttp.ClientTimeout(total=15)
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("swapTransaction"):
                            self._last_swap_error = None
                            return data
                        self._last_swap_error = (
                            f"200 but no swapTransaction from {base_url.split('/')[2]}")
                    else:
                        body = (await resp.text())[:160]
                        # WARNING, not debug. "Failed to build Jupiter swap transaction"
                        # with the cause logged below the production log level is how
                        # three separate blockers each cost a day to find.
                        self._last_swap_error = (
                            f"HTTP {resp.status} from {base_url.split('/')[2]}: {body}")
                        if resp.status in (429, 503):
                            logger.warning("Jupiter swap build rate limited by %s — "
                                           "will retry", base_url.split("/")[2])
                        else:
                            logger.warning("Jupiter swap build failed: %s",
                                           self._last_swap_error)
            except Exception as e:
                self._last_swap_error = f"{type(e).__name__} on {base_url.split('/')[2]}: {e}"
                logger.warning("Jupiter swap build error: %s", self._last_swap_error)
        return None

    # ──────────────────────────────────────────────
    #  Send + CONFIRM  (the single most important fix in this file)
    # ──────────────────────────────────────────────

    async def _get_block_height(self) -> int | None:
        d = await self._rpc("getBlockHeight", [{"commitment": "confirmed"}], timeout=8.0)
        if d and isinstance(d.get("result"), int):
            return d["result"]
        return None

    async def _send_and_confirm(self, signed_tx_b64: str, last_valid_block_height: int = None,
                                 label: str = "tx") -> dict:
        """
        Broadcast and then ACTUALLY CONFIRM.

        Old behaviour: sendTransaction with skipPreflight=True, return the signature,
        call it success. A transaction that failed on chain (slippage, insufficient
        rent) was recorded as a completed trade, creating phantom positions with
        fabricated PnL. That is the root of the fake +13.2%.

        New behaviour:
          * preflight ENABLED so insufficient-rent / bad-route failures are caught
            before any money moves and are reported as failures,
          * poll getSignatureStatuses until confirmed or finalized,
          * give up when the blockhash expires (tx can no longer land),
          * surface the on-chain error verbatim.

        Returns {"success", "signature", "err", "confirmed", "error"}.
        """
        send_params = [
            signed_tx_b64,
            {
                "encoding": "base64",
                "skipPreflight": False,
                "preflightCommitment": "confirmed",
                "maxRetries": 3,
            },
        ]

        sig = None
        send_error = None
        for attempt in range(2):
            d = await self._rpc("sendTransaction", send_params, timeout=20.0)
            if d is None:
                send_error = "No RPC answered sendTransaction"
            elif "error" in d:
                err = d["error"]
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                send_error = msg
                # A simulation failure is deterministic — do not retry it.
                logger.error("%s rejected in preflight: %s", label, msg)
                data = err.get("data") if isinstance(err, dict) else None
                if isinstance(data, dict) and data.get("logs"):
                    for ln in data["logs"][-6:]:
                        logger.error("  preflight log: %s", ln)
                return {"success": False, "signature": None, "err": msg,
                        "confirmed": False, "error": f"Preflight rejected: {msg}"}
            else:
                sig = d.get("result")
                if sig:
                    break
            if attempt == 0:
                await asyncio.sleep(1.0)

        if not sig:
            return {"success": False, "signature": None, "err": send_error,
                    "confirmed": False, "error": send_error or "Transaction was not accepted by any RPC"}

        logger.info("%s broadcast: %s — awaiting confirmation...", label, sig)

        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            await asyncio.sleep(1.5)

            d = await self._rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}], timeout=10.0)
            if d and "error" not in d:
                values = ((d.get("result") or {}).get("value")) or [None]
                st = values[0]
                if st:
                    if st.get("err"):
                        logger.error("%s FAILED on chain: %s | %s", label, st["err"], f"https://solscan.io/tx/{sig}")
                        return {"success": False, "signature": sig, "err": st["err"],
                                "confirmed": True, "error": f"Transaction failed on chain: {st['err']}"}
                    status = st.get("confirmationStatus")
                    if status in ("confirmed", "finalized"):
                        logger.info("%s CONFIRMED (%s): https://solscan.io/tx/%s", label, status, sig)
                        return {"success": True, "signature": sig, "err": None, "confirmed": True, "error": None}

            # Not yet visible — has the blockhash expired?
            if last_valid_block_height:
                h = await self._get_block_height()
                if h is not None and h > last_valid_block_height:
                    logger.error("%s EXPIRED unconfirmed (block %d > %d)", label, h, last_valid_block_height)
                    return {"success": False, "signature": sig, "err": "blockhash expired",
                            "confirmed": False,
                            "error": "Transaction expired without landing (blockhash no longer valid)"}

        logger.error("%s confirmation TIMED OUT after 90s: %s", label, sig)
        return {"success": False, "signature": sig, "err": "confirmation timeout", "confirmed": False,
                "error": "Timed out waiting for confirmation — treating as failed and will reconcile"}

    # ──────────────────────────────────────────────
    #  Realized fills — read the truth back off the chain
    # ──────────────────────────────────────────────

    async def get_realized_swap(self, signature: str, owner: str,
                                 input_mint: str, output_mint: str) -> dict | None:
        """
        What the swap ACTUALLY did, from the confirmed transaction's balance deltas.

        This replaces the quote's `outAmount` estimate everywhere. Without it the
        recorded entry price is a guess and every PnL figure downstream is fiction.
        """
        for attempt in range(4):
            d = await self._rpc(
                "getTransaction",
                [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
                timeout=20.0,
            )
            r = (d or {}).get("result")
            if r:
                break
            await asyncio.sleep(1.5 * (attempt + 1))
        else:
            return None

        meta = r.get("meta") or {}
        if meta.get("err"):
            return {"failed": True, "err": meta["err"]}

        fee_lamports = int(meta.get("fee", 0) or 0)

        def token_delta(mint: str) -> tuple[float, int, int]:
            """(ui_delta, raw_delta, decimals) for `owner`'s holdings of `mint`."""
            def total(bals):
                raw, dec = 0, 0
                for b in bals or []:
                    if b.get("mint") == mint and b.get("owner") == owner:
                        amt = b.get("uiTokenAmount") or {}
                        raw += int(amt.get("amount", 0) or 0)
                        dec = int(amt.get("decimals", 0) or 0)
                return raw, dec

            pre_raw, pre_dec = total(meta.get("preTokenBalances"))
            post_raw, post_dec = total(meta.get("postTokenBalances"))
            dec = post_dec or pre_dec
            raw_delta = post_raw - pre_raw
            return (raw_delta / (10 ** dec) if dec else float(raw_delta)), raw_delta, dec

        # Native SOL delta for the fee payer (account index 0)
        try:
            pre_sol = int((meta.get("preBalances") or [0])[0])
            post_sol = int((meta.get("postBalances") or [0])[0])
            sol_delta = (post_sol - pre_sol) / 1e9
        except Exception:
            sol_delta = 0.0

        out = {"failed": False, "fee_sol": fee_lamports / 1e9, "sol_delta": sol_delta}

        if output_mint == SOL_MINT:
            # Received SOL: back out the fee so we measure the swap, not the cost of it
            out["out_ui"] = max(0.0, sol_delta + fee_lamports / 1e9)
            out["out_raw"] = int(round(out["out_ui"] * 1e9))
            out["out_decimals"] = 9
        else:
            ui, raw, dec = token_delta(output_mint)
            out["out_ui"], out["out_raw"], out["out_decimals"] = ui, raw, dec

        if input_mint == SOL_MINT:
            spent = max(0.0, -(sol_delta + fee_lamports / 1e9))
            out["in_ui"], out["in_raw"], out["in_decimals"] = spent, int(round(spent * 1e9)), 9
        else:
            ui, raw, dec = token_delta(input_mint)
            out["in_ui"], out["in_raw"], out["in_decimals"] = -ui, -raw, dec

        return out

    # ──────────────────────────────────────────────
    #  Core swap
    # ──────────────────────────────────────────────

    async def _execute_swap(self, keypair: Keypair, input_mint: str, output_mint: str,
                             raw_amount: int, slippage_bps: int, label: str) -> dict:
        """Quote -> build -> sign -> send -> confirm -> read realized amounts."""
        owner = str(keypair.pubkey())

        conf = None
        # Attempt 1 at a cheap priority fee; attempt 2 only if the first EXPIRED
        # without landing (never if it failed on chain — that is deterministic).
        for urgent in (False, True):
            quote = await self._get_quote(input_mint, output_mint, raw_amount, slippage_bps,
                                           dynamic_slippage=True)
            if not quote and getattr(self, "_last_quote_was_transport", False):
                # Nobody could be ASKED, which is not the same as no route existing.
                # Observed live: a token with 3 routes and $844k of liquidity reported as
                # unroutable because both hosts were throttled at that instant.
                logger.warning("Jupiter quote unreachable (%s) — retrying once",
                               self._last_quote_error)
                await asyncio.sleep(3.0)
                quote = await self._get_quote(input_mint, output_mint, raw_amount,
                                              slippage_bps, dynamic_slippage=True)

            if not quote:
                detail = getattr(self, "_last_quote_error", None) or "no detail"
                if getattr(self, "_last_quote_was_transport", False):
                    msg = (f"Could not reach Jupiter to quote this pair ({detail}). "
                           "The token is probably fine — this is throttling.")
                else:
                    msg = f"No Jupiter route / liquidity for this pair ({detail})"
                return {"success": False, "error": msg}

            swap = await self._build_swap_tx(quote, owner, urgent=urgent)
            if not swap:
                # Carry the actual reason through to Telegram instead of a generic string.
                return {"success": False,
                        "error": ("Failed to build Jupiter swap transaction — "
                                  f"{getattr(self, '_last_swap_error', None) or 'no detail'}")}

            try:
                raw_tx = base64.b64decode(swap["swapTransaction"])
                tx = VersionedTransaction.from_bytes(raw_tx)
                signed = VersionedTransaction(tx.message, [keypair])
                signed_b64 = base64.b64encode(bytes(signed)).decode("utf-8")
            except Exception as e:
                return {"success": False, "error": f"Failed to sign swap transaction: {e}"}

            conf = await self._send_and_confirm(
                signed_b64, swap.get("lastValidBlockHeight"),
                label=f"{label}{' [urgent retry]' if urgent else ''}",
            )
            if conf.get("success"):
                break
            # Only an expiry is worth re-sending. A chain failure or preflight
            # rejection would just fail again and cost another fee.
            if conf.get("err") != "blockhash expired":
                break
            logger.warning("%s expired at normal priority — retrying once with a high tip", label)

        if not conf or not conf.get("success"):
            return {
                "success": False,
                "error": (conf or {}).get("error") or "Swap did not confirm",
                "signature": (conf or {}).get("signature"),
                "on_chain_err": (conf or {}).get("err"),
            }

        sig = conf["signature"]
        realized = await self.get_realized_swap(sig, owner, input_mint, output_mint)

        if not realized or realized.get("failed"):
            # Confirmed as success but we cannot read it back — refuse to invent numbers.
            return {
                "success": False,
                "error": "Confirmed but could not read realized amounts; flagging for reconciliation",
                "signature": sig,
                "needs_reconcile": True,
            }

        return {
            "success": True,
            "signature": sig,
            "solscan_url": f"https://solscan.io/tx/{sig}",
            "in_ui": realized["in_ui"],
            "in_raw": realized["in_raw"],
            "out_ui": realized["out_ui"],
            "out_raw": realized["out_raw"],
            "out_decimals": realized["out_decimals"],
            "fee_sol": realized["fee_sol"],
            "quoted_out_raw": int(quote.get("outAmount", 0) or 0),
            "price_impact_pct": float(quote.get("priceImpactPct", 0) or 0),
            "wallet": owner,
        }

    # ──────────────────────────────────────────────
    #  Buy
    # ──────────────────────────────────────────────

    async def buy_token(self, private_key_b58: str, token_mint: str, amount_usd: float,
                         slippage_bps: int = 300, sol_price: float = None,
                         auto_gas: bool = True) -> dict:
        """
        Buy `amount_usd` of `token_mint`, spending USDC when available else SOL.

        Returns, on success, the REALIZED fill:
          entry_price_usd  — USD actually paid per token (what SL/TP must be based on)
          tokens_received  — real UI amount now in the wallet
          usd_spent        — real USD that left the wallet
        """
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
        except Exception as e:
            return {"success": False, "error": f"Invalid SOLANA_PRIVATE_KEY: {e}"}
        owner = str(keypair.pubkey())

        if amount_usd <= 0:
            return {"success": False, "error": "Position size must be positive"}

        # 1. Gas pre-flight with real rent math (and self-heal if we can)
        gas = await self.gas_requirement_lamports(owner, token_mint)
        if not gas.get("ok"):
            if auto_gas and gas.get("shortfall_lamports", 0) > 0:
                top = await self.ensure_gas(private_key_b58)
                if not top.get("success") and not top.get("skipped"):
                    return {"success": False, "error": top.get("error") or gas.get("reason")}
                gas = await self.gas_requirement_lamports(owner, token_mint)
            if not gas.get("ok"):
                return {"success": False, "error": gas.get("reason") or "Insufficient SOL for gas",
                        "gas_blocked": True}

        # 2. Choose the funding asset
        #
        # Read the balance with retries. Refusing to spend against an unknown balance is
        # right, but giving up after ONE attempt threw away live signals every time the
        # public RPCs were briefly throttled — twice in one evening. A signal stays valid
        # for MAX_SIGNAL_AGE_SECONDS, so a few seconds of retry is nearly free.
        usdc_bal = None
        for attempt, delay in enumerate((0.0, 2.0, 5.0), start=1):
            if delay:
                await asyncio.sleep(delay)
            usdc_bal = await self.get_usdc_balance(owner)
            if usdc_bal is not None:
                if attempt > 1:
                    logger.info("USDC balance read recovered on attempt %d: $%.2f",
                                attempt, usdc_bal)
                break
            logger.warning("USDC balance read failed (attempt %d/3) for %s", attempt,
                           token_mint[:12])

        if usdc_bal is None:
            # Never guess at the balance before spending real money.
            return {"success": False,
                    "error": "Could not read USDC balance (all RPCs failed after 3 "
                             "attempts) — refusing to size a trade against an unknown "
                             "balance. Set SOLANA_RPC_URL to a dedicated endpoint."}
        sol_bal_lamports = gas.get("spendable_lamports", 0)

        if usdc_bal >= max(1.0, amount_usd * 0.5):
            input_mint = USDC_MINT
            spend_usd = min(amount_usd, usdc_bal)
            raw_amount = int(round(spend_usd * 1e6))
            curr = "USDC"
        else:
            if sol_price is None:
                sol_price = await self.get_sol_price_usd()
            if not sol_price or sol_price <= 0:
                return {"success": False, "error": "Could not determine SOL price; refusing to size a SOL-funded buy"}
            # Only SOL above the gas requirement may be spent on the position
            tradable_lamports = max(0, sol_bal_lamports - gas["required_lamports"])
            want_lamports = int(round((amount_usd / sol_price) * 1e9))
            raw_amount = min(want_lamports, tradable_lamports)
            if raw_amount <= 0:
                return {
                    "success": False,
                    "gas_blocked": True,
                    "error": (
                        f"No spendable capital: ${usdc_bal:.2f} USDC and "
                        f"{tradable_lamports / 1e9:.6f} SOL free after reserving gas."
                    ),
                }
            input_mint = SOL_MINT
            spend_usd = (raw_amount / 1e9) * sol_price
            curr = "SOL"

        logger.info(
            "LIVE BUY: $%.2f via %s -> %s (new ATA: %s) for %s",
            spend_usd, curr, token_mint[:10], gas.get("needs_ata"), owner[:8],
        )

        res = await self._execute_swap(
            keypair=keypair,
            input_mint=input_mint,
            output_mint=token_mint,
            raw_amount=raw_amount,
            slippage_bps=slippage_bps,
            label=f"BUY {token_mint[:8]}",
        )
        if not res.get("success"):
            return res

        tokens = res["out_ui"]
        if tokens <= 0:
            return {"success": False, "signature": res.get("signature"),
                    "error": "Swap confirmed but zero tokens were received", "needs_reconcile": True}

        # Real USD spent (USDC 1:1; SOL priced at the moment of the fill)
        if input_mint == USDC_MINT:
            usd_spent = res["in_ui"]
        else:
            px = sol_price or await self.get_sol_price_usd() or 0.0
            usd_spent = res["in_ui"] * px

        entry_price = usd_spent / tokens if tokens > 0 else 0.0

        logger.info(
            "LIVE BUY FILLED: %.6f tokens for $%.4f -> realized entry $%.10f | impact %.3f%% | %s",
            tokens, usd_spent, entry_price, res.get("price_impact_pct", 0) * 100, res["solscan_url"],
        )

        res.update({
            "currency_used": curr,
            "tokens_received": tokens,
            "tokens_received_raw": res["out_raw"],
            "usd_spent": usd_spent,
            "entry_price_usd": entry_price,
            "input_amount": res["in_ui"],
            # kept for backwards compatibility with existing call sites
            "estimated_tokens": tokens,
        })
        return res

    # ──────────────────────────────────────────────
    #  Sell
    # ──────────────────────────────────────────────

    async def sell_token(self, private_key_b58: str, token_mint: str, sell_ratio: float = 1.0,
                          slippage_bps: int = 500, sell_raw_amount: int = None) -> dict:
        """
        Sell into USDC (falling back to SOL if no USDC route exists).

        `sell_raw_amount` sells an exact base-unit amount — preferred, because a ratio
        applied to a stale RPC balance is how the old code tried to sell 50% of a
        pre-TP1 balance one second after TP1 and blew up with slippage error 6024.

        Returns realized `usd_received` and `exit_price_usd`.
        """
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
        except Exception as e:
            return {"success": False, "error": f"Invalid SOLANA_PRIVATE_KEY: {e}"}
        owner = str(keypair.pubkey())

        # Read the live balance, retrying so RPC indexer lag doesn't look like "sold out"
        raw_available, decimals = 0, 0
        for attempt in range(3):
            bal = await self.get_token_balance(owner, token_mint)
            raw_available = bal.get("raw_amount", 0)
            decimals = bal.get("decimals", 0)
            if raw_available > 0:
                break
            if attempt < 2:
                await asyncio.sleep(2.0)

        if raw_available <= 0:
            return {"success": False, "error": "Zero token balance in wallet", "zero_balance": True}

        if sell_raw_amount is not None:
            sell_raw = min(int(sell_raw_amount), raw_available)
        else:
            sell_raw = int(raw_available * max(0.0, min(1.0, sell_ratio)))

        # Never leave unsellable dust: if we'd leave <2% behind, just sell it all
        if raw_available - sell_raw < raw_available * 0.02:
            sell_raw = raw_available
        if sell_raw <= 0:
            return {"success": False, "error": "Computed sell amount is zero"}

        # Gas check (no new ATA needed for a sell into an existing USDC account)
        gas = await self.gas_requirement_lamports(owner, USDC_MINT)
        if not gas.get("ok"):
            top = await self.ensure_gas(private_key_b58)
            if not top.get("success") and not top.get("skipped"):
                logger.error("Sell blocked by gas: %s", top.get("error"))
                return {"success": False, "error": top.get("error") or gas.get("reason"), "gas_blocked": True}

        logger.info(
            "LIVE SELL: %d / %d base units of %s (%.1f%%) -> USDC",
            sell_raw, raw_available, token_mint[:10], 100.0 * sell_raw / raw_available,
        )

        out_mint = USDC_MINT
        res = await self._execute_swap(
            keypair=keypair, input_mint=token_mint, output_mint=USDC_MINT,
            raw_amount=sell_raw, slippage_bps=slippage_bps, label=f"SELL {token_mint[:8]}",
        )

        if not res.get("success") and "route" in (res.get("error") or "").lower():
            logger.info("No USDC route for %s, retrying into SOL...", token_mint[:10])
            out_mint = SOL_MINT
            res = await self._execute_swap(
                keypair=keypair, input_mint=token_mint, output_mint=SOL_MINT,
                raw_amount=sell_raw, slippage_bps=slippage_bps, label=f"SELL->SOL {token_mint[:8]}",
            )

        if not res.get("success"):
            return res

        if out_mint == USDC_MINT:
            usd_received = res["out_ui"]
        else:
            px = await self.get_sol_price_usd() or 0.0
            usd_received = res["out_ui"] * px

        tokens_sold = abs(res["in_ui"]) or (sell_raw / (10 ** decimals) if decimals else sell_raw)
        exit_price = usd_received / tokens_sold if tokens_sold > 0 else 0.0

        logger.info(
            "LIVE SELL FILLED: %.6f tokens -> $%.4f | realized exit $%.10f | %s",
            tokens_sold, usd_received, exit_price, res["solscan_url"],
        )

        res.update({
            "tokens_sold": tokens_sold,
            "tokens_sold_raw": sell_raw,
            "usd_received": usd_received,
            "exit_price_usd": exit_price,
            "output_mint": out_mint,
            "usdc_received": usd_received if out_mint == USDC_MINT else 0.0,
            "sol_received": res["out_ui"] if out_mint == SOL_MINT else 0.0,
        })
        return res

    # Back-compat alias: the name lied (it sells into USDC), but call sites use it.
    async def sell_token_for_sol(self, private_key_b58: str, token_mint: str,
                                  sell_ratio: float = 1.0, slippage_bps: int = 500,
                                  sell_raw_amount: int = None) -> dict:
        return await self.sell_token(private_key_b58, token_mint, sell_ratio,
                                      slippage_bps, sell_raw_amount)

    # ──────────────────────────────────────────────
    #  Rent reclaim — free SOL that is currently locked in dead accounts
    # ──────────────────────────────────────────────

    async def list_empty_token_accounts(self, owner: str) -> list[dict]:
        """Every zero-balance token account, with the rent each one is holding."""
        found = []
        for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            d = await self._rpc(
                "getTokenAccountsByOwner",
                [owner, {"programId": program}, {"encoding": "jsonParsed"}],
                timeout=20.0,
            )
            if not d or "error" in d:
                continue
            for acc in ((d.get("result") or {}).get("value")) or []:
                try:
                    parsed = acc["account"]["data"]["parsed"]
                    info = parsed["info"]
                    raw = int(info["tokenAmount"].get("amount", 0) or 0)
                    if raw != 0:
                        continue

                    # CLOSABILITY. A zero balance is not sufficient — attempting to close
                    # an account we are not permitted to close fails the WHOLE batch
                    # transaction with OwnerMismatch (0x4), which is what made the first
                    # live reclaim recover nothing from 34 accounts.
                    if info.get("owner") != owner:
                        continue

                    # If a closeAuthority is set to anyone else, only THEY can close it.
                    close_auth = info.get("closeAuthority")
                    if close_auth and close_auth != owner:
                        continue

                    # Frozen accounts cannot be closed.
                    if info.get("state") not in (None, "initialized"):
                        continue

                    # Token-2022 with withheld transfer fees must have them harvested
                    # to the mint first; closing is rejected until then.
                    withheld = 0
                    for ext in (parsed.get("extensions") or []) + (info.get("extensions") or []):
                        if ext.get("extension") == "transferFeeAmount":
                            try:
                                withheld = int(
                                    (ext.get("state") or {}).get("withheldAmount", 0) or 0
                                )
                            except (TypeError, ValueError):
                                withheld = 0
                    if withheld > 0:
                        continue

                    found.append({
                        "pubkey": acc["pubkey"],
                        "mint": info.get("mint"),
                        "program": program,
                        "lamports": int(acc["account"].get("lamports", 0) or 0),
                    })
                except Exception:
                    continue
        return found

    async def list_nonempty_token_accounts(self, owner: str) -> list[dict]:
        """
        Every token account holding a positive balance. Used by reconciliation to spot
        orphans — tokens sitting in the wallet with no open position tracking them,
        which is what a DB wipe on an ephemeral disk leaves behind.
        """
        found = []
        for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            d = await self._rpc(
                "getTokenAccountsByOwner",
                [owner, {"programId": program}, {"encoding": "jsonParsed"}],
                timeout=20.0,
            )
            if not d or "error" in d:
                continue
            for acc in ((d.get("result") or {}).get("value")) or []:
                try:
                    info = acc["account"]["data"]["parsed"]["info"]
                    amt = info["tokenAmount"]
                    raw = int(amt.get("amount", 0) or 0)
                    if raw > 0:
                        found.append({
                            "pubkey": acc["pubkey"],
                            "mint": info.get("mint"),
                            "program": program,
                            "raw_amount": raw,
                            "ui_amount": float(amt.get("uiAmount") or 0.0),
                            "decimals": int(amt.get("decimals", 0) or 0),
                        })
                except Exception:
                    continue
        return found

    async def close_empty_token_accounts(self, private_key_b58: str, max_per_tx: int = 12,
                                          max_accounts: int = 48) -> dict:
        """
        Close zero-balance token accounts and recover their rent as spendable SOL.

        On this wallet that is ~0.0517 SOL locked across 34 dead accounts — about 26x
        the entire current SOL balance, and the difference between "cannot open any new
        position" and "can trade normally".
        """
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
        except Exception as e:
            return {"success": False, "error": f"Invalid SOLANA_PRIVATE_KEY: {e}"}
        owner_pub = keypair.pubkey()
        owner = str(owner_pub)

        # The proactive keeper and the gas-starved path both call this; without a throttle
        # they fire back to back and double the RPC load on an already-limited host.
        if time.monotonic() - self._last_reclaim_ts < 120:
            return {"success": False, "closed": 0, "reclaimed_sol": 0.0,
                    "throttled": True, "message": "Reclaim ran recently; skipping"}
        self._last_reclaim_ts = time.monotonic()

        empties = await self.list_empty_token_accounts(owner)
        # Never close the USDC or WSOL accounts — we need them for every trade.
        empties = [e for e in empties if e.get("mint") not in (USDC_MINT, SOL_MINT)][:max_accounts]

        if not empties:
            return {"success": True, "closed": 0, "reclaimed_sol": 0.0,
                    "message": "No empty token accounts to close"}

        total_lamports = sum(e["lamports"] for e in empties)
        logger.info(
            "RENT RECLAIM: closing %d empty token accounts to recover %.6f SOL",
            len(empties), total_lamports / 1e9,
        )

        closed, reclaimed, sigs, errors = 0, 0, [], []

        for i in range(0, len(empties), max_per_tx):
            batch = empties[i:i + max_per_tx]
            ixs = []
            for e in batch:
                ixs.append(Instruction(
                    program_id=Pubkey.from_string(e["program"]),
                    accounts=[
                        AccountMeta(pubkey=Pubkey.from_string(e["pubkey"]), is_signer=False, is_writable=True),
                        AccountMeta(pubkey=owner_pub, is_signer=False, is_writable=True),
                        AccountMeta(pubkey=owner_pub, is_signer=True, is_writable=False),
                    ],
                    data=bytes([IX_CLOSE_ACCOUNT]),
                ))

            bh = await self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}], timeout=10.0)
            try:
                blockhash = bh["result"]["value"]["blockhash"]
                lvbh = bh["result"]["value"]["lastValidBlockHeight"]
            except Exception:
                errors.append("Could not fetch blockhash")
                continue

            try:
                msg = MessageV0.try_compile(
                    payer=owner_pub, instructions=ixs,
                    address_lookup_table_accounts=[],
                    recent_blockhash=Hash.from_string(blockhash),
                )
                tx = VersionedTransaction(msg, [keypair])
                signed_b64 = base64.b64encode(bytes(tx)).decode("utf-8")
            except Exception as e:
                errors.append(f"Failed to build close tx: {e}")
                continue

            conf = await self._send_and_confirm(signed_b64, lvbh, label=f"CLOSE {len(batch)} ATAs")
            if conf.get("success"):
                closed += len(batch)
                reclaimed += sum(e["lamports"] for e in batch)
                sigs.append(conf["signature"])
                continue

            # One un-closable account rejects the entire transaction, so retry the batch
            # one account at a time and salvage the rest instead of losing all of it.
            if len(batch) > 1:
                logger.info("Batch of %d rejected — retrying individually", len(batch))
                for e in batch:
                    one = await self._close_one(keypair, owner_pub, e)
                    if one:
                        closed += 1
                        reclaimed += e["lamports"]
                        sigs.append(one)
                    await asyncio.sleep(0.4)
            else:
                errors.append(conf.get("error") or "close failed")

        new_sol = await self.get_sol_balance(owner)
        logger.info("RENT RECLAIM done: closed %d of %d accounts, recovered %.6f SOL (SOL now %s)",
                    closed, len(empties), reclaimed / 1e9,
                    f"{new_sol:.6f}" if new_sol is not None else "unreadable")

        return {
            "success": closed > 0,
            "closed": closed,
            "found": len(empties),
            "reclaimed_sol": reclaimed / 1e9,
            "signatures": sigs,
            "errors": errors,
            "sol_balance": new_sol,
        }

    async def _close_one(self, keypair, owner_pub, entry: dict) -> str | None:
        """Close a single token account. Used to salvage a batch that was rejected."""
        try:
            ix = Instruction(
                program_id=Pubkey.from_string(entry["program"]),
                accounts=[
                    AccountMeta(pubkey=Pubkey.from_string(entry["pubkey"]),
                                is_signer=False, is_writable=True),
                    AccountMeta(pubkey=owner_pub, is_signer=False, is_writable=True),
                    AccountMeta(pubkey=owner_pub, is_signer=True, is_writable=False),
                ],
                data=bytes([IX_CLOSE_ACCOUNT]),
            )
            bh = await self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}], timeout=10.0)
            blockhash = bh["result"]["value"]["blockhash"]
            lvbh = bh["result"]["value"]["lastValidBlockHeight"]
            msg = MessageV0.try_compile(
                payer=owner_pub, instructions=[ix],
                address_lookup_table_accounts=[],
                recent_blockhash=Hash.from_string(blockhash),
            )
            tx = VersionedTransaction(msg, [keypair])
            conf = await self._send_and_confirm(
                base64.b64encode(bytes(tx)).decode("utf-8"), lvbh,
                label=f"CLOSE {entry['mint'][:8] if entry.get('mint') else '?'}",
            )
            return conf.get("signature") if conf.get("success") else None
        except Exception as e:
            logger.debug("Single close failed for %s: %s", entry.get("pubkey", "")[:12], e)
            return None

    # ──────────────────────────────────────────────
    #  Withdraw
    # ──────────────────────────────────────────────

    async def transfer_sol(self, private_key_b58: str, destination_address: str,
                            sol_amount: float) -> dict:
        """Transfer native SOL out, always leaving the rent floor + a fee reserve behind."""
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
            user_pub = keypair.pubkey()
            dest_pub = Pubkey.from_string(destination_address.strip())

            have = await self.get_sol_balance_lamports(str(user_pub))
            if have is None:
                return {"success": False, "error": "Could not read SOL balance"}

            sys_floor = await self.get_min_rent(0)
            reserve = sys_floor + BASE_FEE_LAMPORTS + 10_000
            max_withdrawable = max(0, have - reserve)
            if max_withdrawable <= 0:
                return {"success": False,
                        "error": (f"Insufficient SOL to withdraw: {have / 1e9:.6f} SOL on chain, "
                                  f"{reserve / 1e9:.6f} must stay for rent + fees.")}

            lamports = int(round(sol_amount * 1e9)) if sol_amount and sol_amount > 0 else max_withdrawable
            lamports = min(lamports, max_withdrawable)
            if lamports <= 0:
                return {"success": False, "error": "Amount too small after reserves"}

            bh = await self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}], timeout=10.0)
            try:
                blockhash = bh["result"]["value"]["blockhash"]
                lvbh = bh["result"]["value"]["lastValidBlockHeight"]
            except Exception:
                return {"success": False, "error": "Failed to get recent blockhash"}

            ix = transfer(TransferParams(from_pubkey=user_pub, to_pubkey=dest_pub, lamports=lamports))
            msg = MessageV0.try_compile(
                payer=user_pub, instructions=[ix],
                address_lookup_table_accounts=[],
                recent_blockhash=Hash.from_string(blockhash),
            )
            tx = VersionedTransaction(msg, [keypair])
            signed_b64 = base64.b64encode(bytes(tx)).decode("utf-8")

            conf = await self._send_and_confirm(signed_b64, lvbh, label="WITHDRAW SOL")
            if not conf.get("success"):
                return {"success": False, "error": conf.get("error") or "Transfer did not confirm"}

            sig = conf["signature"]
            remaining = await self.get_sol_balance(str(user_pub))
            return {
                "success": True,
                "signature": sig,
                "solscan_url": f"https://solscan.io/tx/{sig}",
                "amount_sol": lamports / 1e9,
                "remaining_balance": remaining if remaining is not None else 0.0,
                "from_address": str(user_pub),
                "to_address": destination_address.strip(),
            }
        except Exception as e:
            logger.error("transfer_sol error: %s", e, exc_info=True)
            return {"success": False, "error": str(e)}

    async def transfer_usdc(self, private_key_b58: str, destination_address: str,
                             usdc_amount: float = 0.0) -> dict:
        """Withdraw USDC (the asset the book is actually denominated in)."""
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
        except Exception as e:
            return {"success": False, "error": f"Invalid SOLANA_PRIVATE_KEY: {e}"}
        owner = str(keypair.pubkey())

        bal = await self.get_usdc_balance(owner)
        if bal is None:
            return {"success": False, "error": "Could not read USDC balance"}
        amount = bal if usdc_amount <= 0 else min(usdc_amount, bal)
        if amount <= 0:
            return {"success": False, "error": f"No USDC to withdraw (balance ${bal:.2f})"}

        # A plain SPL transfer needs the destination ATA to exist; routing through
        # Jupiter is not appropriate for a withdrawal, so we require it.
        dest_ata = derive_ata(destination_address.strip(), USDC_MINT)
        d = await self._rpc("getAccountInfo", [dest_ata, {"encoding": "base64"}], timeout=8.0)
        if not ((d or {}).get("result") or {}).get("value"):
            return {"success": False,
                    "error": ("Destination has no USDC token account. Send USDC to it once from "
                              "any wallet first, or withdraw SOL instead.")}

        return {"success": False,
                "error": "USDC withdrawal is not enabled yet — use /withdraw sol, or move USDC from Phantom."}
