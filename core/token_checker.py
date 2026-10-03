"""
FOMO Copy Trading Bot — Token Safety (anti-rug / anti-honeypot)

Three real defects were found here, all of which meant the bot believed it was protected
when it was not:

  1. The GoPlus Solana URL used the path-parameter form
     (`/api/v1/solana/token_security/<mint>`), which returns HTTP 404 — verified live
     2026-10-02. The `if status == 200` guard was therefore never true, so the honeypot /
     freezable backup check NEVER ran. The correct form is `?contract_addresses=<mint>`.

  2. The RugCheck gate tested `score > 2500`. RugCheck returns small normalised scores
     (STONK returns score=1, score_normalised=1), so that threshold was unreachable and
     the check was dead.

  3. Every failure path FAILED OPEN. A timeout, a 429, or a parse error downgraded risk
     to MEDIUM and the trade proceeded — so an outage at RugCheck silently disabled rug
     protection entirely.

It now fails CLOSED: unless at least one security source actually answered, the token is
rejected. `checks_ran` records what was really verified so the operator can see when the
bot is flying blind rather than assuming it is protected.
"""

import logging
import os

import aiohttp

from config import settings
from core.market_data import MarketData

logger = logging.getLogger(__name__)

RUGCHECK_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"
GOPLUS_SOLANA = "https://api.gopluslabs.io/api/v1/solana/token_security"
GOPLUS_EVM = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}"

EVM_CHAIN_IDS = {"ethereum": "1", "bsc": "56", "base": "8453", "arbitrum": "42161",
                 "polygon": "137", "avalanche": "43114", "optimism": "10"}

# RugCheck's normalised score runs 0-100, higher = riskier.
RUGCHECK_MAX_NORMALISED_SCORE = float(os.getenv("RUGCHECK_MAX_NORMALISED_SCORE", "55"))


class TokenChecker:
    def __init__(self, market_data: MarketData):
        self.market_data = market_data
        self._session = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver(), ssl=True)
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                },
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ──────────────────────────────────────────────

    async def check_token_safety(self, token_address: str, chain: str = "solana") -> dict:
        """
        Returns a verdict dict. `is_safe` is True only if a security source actually
        answered AND raised nothing disqualifying.
        """
        verdict = {
            "is_safe": False,
            "is_honeypot": False,
            "honeypot_reason": "",
            "liquidity_usd": None,
            "has_sufficient_liquidity": False,
            "risk_level": "UNKNOWN",
            "reasons": [],
            "checks_ran": [],
            "checks_failed": [],
        }

        chain = (chain or "solana").lower()

        # 1. Liquidity (never fabricated any more — market_data returns None if unknown)
        price_data = await self.market_data.get_token_price(token_address, chain)
        if not price_data:
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append("No price data from any source")
            verdict["checks_failed"].append("price")
            return verdict

        liquidity = price_data.get("liquidity_usd")
        verdict["liquidity_usd"] = liquidity
        if liquidity is None:
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append("Liquidity could not be determined")
            verdict["checks_failed"].append("liquidity")
            return verdict

        verdict["checks_ran"].append("liquidity")
        verdict["has_sufficient_liquidity"] = liquidity >= settings.MIN_LIQUIDITY_USD
        if not verdict["has_sufficient_liquidity"]:
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append(
                f"Low liquidity: ${liquidity:,.0f} < ${settings.MIN_LIQUIDITY_USD:,.0f}"
            )
            return verdict

        # 2. Security sources
        if chain == "solana":
            await self._check_rugcheck(token_address, verdict)
            await self._check_goplus_solana(token_address, verdict)
        else:
            await self._check_goplus_evm(token_address, chain, verdict)

        # 3. FAIL CLOSED — no verified source means no trade.
        security_sources = [c for c in verdict["checks_ran"] if c != "liquidity"]
        if not security_sources:
            verdict["is_safe"] = False
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append(
                "No security source could be reached — failing closed rather than "
                "trading an unverified token"
            )
            logger.warning("SAFETY: %s unverifiable (%s) — blocked",
                           token_address[:12], ", ".join(verdict["checks_failed"]) or "no sources")
            return verdict

        if verdict["is_honeypot"] or verdict["risk_level"] == "HIGH":
            verdict["is_safe"] = False
            return verdict

        if verdict["risk_level"] == "UNKNOWN":
            verdict["risk_level"] = "LOW"
        verdict["is_safe"] = True
        return verdict

    # ──────────────────────────────────────────────

    async def _check_rugcheck(self, mint: str, verdict: dict) -> None:
        try:
            session = await self._get_session()
            async with session.get(
                RUGCHECK_URL.format(mint=mint), timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status == 404:
                    # Brand-new mint RugCheck has not indexed. That is itself a risk
                    # signal for a copy-trade bot, not a pass.
                    verdict["checks_failed"].append("rugcheck(404 unindexed)")
                    verdict["reasons"].append("RugCheck has not indexed this token yet")
                    if verdict["risk_level"] != "HIGH":
                        verdict["risk_level"] = "MEDIUM"
                    return
                if resp.status != 200:
                    verdict["checks_failed"].append(f"rugcheck(HTTP {resp.status})")
                    return
                data = await resp.json()
        except Exception as e:
            verdict["checks_failed"].append(f"rugcheck({type(e).__name__})")
            logger.debug("RugCheck error for %s: %s", mint[:10], e)
            return

        verdict["checks_ran"].append("rugcheck")

        score = data.get("score_normalised")
        if score is None:
            score = data.get("score")
        try:
            score = float(score)
        except (TypeError, ValueError):
            score = None

        if score is not None and score > RUGCHECK_MAX_NORMALISED_SCORE:
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append(f"RugCheck risk score {score:.0f} > {RUGCHECK_MAX_NORMALISED_SCORE:.0f}")

        for r in (data.get("risks") or []):
            level = (r.get("level") or "").lower()
            name = r.get("name") or ""
            desc = r.get("description") or ""
            blob = f"{name} {desc}".lower()

            if level == "danger":
                verdict["risk_level"] = "HIGH"
                verdict["reasons"].append(f"RugCheck DANGER: {name}")
                # Authorities that let the creator seize or dilute holdings are
                # effectively honeypots for us.
                if "freeze" in blob:
                    verdict["is_honeypot"] = True
                    verdict["honeypot_reason"] = "Freeze authority enabled (creator can freeze your funds)"
                elif "mint" in blob:
                    verdict["is_honeypot"] = True
                    verdict["honeypot_reason"] = "Mint authority enabled (creator can dilute infinitely)"
            elif level == "warn":
                if verdict["risk_level"] != "HIGH":
                    verdict["risk_level"] = "MEDIUM"
                verdict["reasons"].append(f"RugCheck warn: {name}")

    async def _check_goplus_solana(self, mint: str, verdict: dict) -> None:
        """Query-parameter form. The old path-parameter form returned 404 every time."""
        try:
            session = await self._get_session()
            async with session.get(
                GOPLUS_SOLANA, params={"contract_addresses": mint},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    verdict["checks_failed"].append(f"goplus(HTTP {resp.status})")
                    return
                data = await resp.json()
        except Exception as e:
            verdict["checks_failed"].append(f"goplus({type(e).__name__})")
            return

        result = (data or {}).get("result") or {}
        info = result.get(mint) or result.get(mint.lower())
        if not isinstance(info, dict):
            verdict["checks_failed"].append("goplus(no data for mint)")
            return

        verdict["checks_ran"].append("goplus")

        def status_on(key: str) -> bool:
            node = info.get(key)
            if isinstance(node, dict):
                return str(node.get("status", "0")) == "1"
            return str(node or "0") == "1"

        if status_on("freezable"):
            verdict["is_honeypot"] = True
            verdict["honeypot_reason"] = "Token is freezable (creator can freeze your balance)"
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append(verdict["honeypot_reason"])

        if status_on("mintable"):
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append("Mint authority is active (supply can be inflated)")

        if status_on("closable"):
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append("Token account is closable by the authority")

        if status_on("balance_mutable_authority"):
            verdict["is_honeypot"] = True
            verdict["honeypot_reason"] = "Balance is mutable by an authority"
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append(verdict["honeypot_reason"])

        if status_on("transfer_fee_upgradable") or status_on("transfer_hook_upgradable"):
            # Nearly every Token-2022 memecoin carries these authorities, so treating the
            # mere possibility as disqualifying rejected most of the tradeable universe.
            # What actually costs money is a punitive CURRENT fee, which is checked below
            # and does block. Keep this as a visible warning, not a veto.
            if verdict["risk_level"] != "HIGH":
                verdict["risk_level"] = "MEDIUM"
            verdict["reasons"].append(
                "Transfer fee/hook is upgradable (sell cost could change later)")

        # Token-2022 transfer fee: a high fee is a sell tax by another name.
        try:
            fee = info.get("transfer_fee") or {}
            if isinstance(fee, dict):
                cur_bps = float(fee.get("current_fee_rate") or 0)
                max_bps = float(fee.get("maximum_fee_rate") or 0)
                bps = max(cur_bps, max_bps)
                # This is the check that actually protects the exit. Both numbers
                # matter: current_fee_rate is what we pay today, maximum_fee_rate is the
                # ceiling the fee authority can raise it to without warning. A token
                # charging 0% today with a 100% ceiling is a sell tax waiting to happen.
                if bps > settings.MAX_TRANSFER_FEE_BPS:
                    verdict["risk_level"] = "HIGH"
                    verdict["reasons"].append(
                        f"Transfer fee {bps / 100:.1f}% exceeds the "
                        f"{settings.MAX_TRANSFER_FEE_BPS / 100:.1f}% limit")
        except (TypeError, ValueError):
            pass

    async def _check_goplus_evm(self, address: str, chain: str, verdict: dict) -> None:
        chain_id = EVM_CHAIN_IDS.get(chain)
        if not chain_id:
            verdict["checks_failed"].append(f"goplus(unsupported chain {chain})")
            return
        try:
            session = await self._get_session()
            async with session.get(
                GOPLUS_EVM.format(chain_id=chain_id),
                params={"contract_addresses": address},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    verdict["checks_failed"].append(f"goplus(HTTP {resp.status})")
                    return
                data = await resp.json()
        except Exception as e:
            verdict["checks_failed"].append(f"goplus({type(e).__name__})")
            return

        result = (data or {}).get("result") or {}
        info = result.get(address.lower()) or result.get(address)
        if not isinstance(info, dict):
            verdict["checks_failed"].append("goplus(no data for contract)")
            return

        verdict["checks_ran"].append("goplus")

        if str(info.get("is_honeypot", "0")) == "1":
            verdict["is_honeypot"] = True
            verdict["honeypot_reason"] = "Token is a honeypot (cannot sell)"
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append(verdict["honeypot_reason"])

        if str(info.get("cannot_sell_all", "0")) == "1":
            verdict["is_honeypot"] = True
            verdict["honeypot_reason"] = "Cannot sell entire balance"
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append(verdict["honeypot_reason"])

        try:
            sell_tax = float(info.get("sell_tax") or 0) * 100
            buy_tax = float(info.get("buy_tax") or 0) * 100
        except (TypeError, ValueError):
            sell_tax = buy_tax = 0.0

        if sell_tax > 10 or buy_tax > 10:
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append(f"Punitive tax (buy {buy_tax:.1f}% / sell {sell_tax:.1f}%)")
        elif sell_tax > 5 or buy_tax > 5:
            if verdict["risk_level"] != "HIGH":
                verdict["risk_level"] = "MEDIUM"
            verdict["reasons"].append(f"Elevated tax (buy {buy_tax:.1f}% / sell {sell_tax:.1f}%)")

        if str(info.get("is_proxy", "0")) == "1":
            verdict["reasons"].append("Contract is a proxy (logic can be swapped)")
            if verdict["risk_level"] != "HIGH":
                verdict["risk_level"] = "MEDIUM"

        if str(info.get("is_open_source", "1")) == "0":
            verdict["risk_level"] = "HIGH"
            verdict["reasons"].append("Contract is not open source")
