"""
FOMO Copy Trading Bot — Solana Live DEX Execution Engine
Executes real on-chain swaps via Jupiter Aggregator API v1 with automatic slippage and signing.
"""

import asyncio
import base64
import logging
import aiohttp
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction
import base58

logger = logging.getLogger("FOMO.SolanaLive")

JUPITER_API_URLS = [
    "https://api.jup.ag/swap/v1",
    "https://public.jupiterapi.com",
]
SOL_MINT = "So11111111111111111111111111111111111111112"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"


class SolanaLiveTrader:
    """Handles real on-chain Solana swaps for copy-trading using Jupiter Aggregator."""

    def __init__(self, rpc_url: str = DEFAULT_RPC):
        self.rpc_url = rpc_url
        self._session = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Accept": "application/json", "User-Agent": "FOMO-Live-Bot/1.0"}
            )
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    # ──────────────────────────────────────────────
    #  Balances
    # ──────────────────────────────────────────────

    async def get_sol_balance(self, pubkey_str: str) -> float:
        """Fetch native SOL balance in SOL units."""
        session = await self._get_session()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getBalance",
            "params": [pubkey_str]
        }
        try:
            async with session.post(self.rpc_url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                data = await resp.json()
                lamports = data.get("result", {}).get("value", 0)
                return lamports / 1e9
        except Exception as e:
            logger.error("Failed to get SOL balance for %s: %s", pubkey_str[:12], e)
            return 0.0

    async def get_token_balance(self, pubkey_str: str, token_mint: str) -> dict:
        """Fetch SPL token balance (uiAmount, rawAmount, decimals)."""
        session = await self._get_session()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTokenAccountsByOwner",
            "params": [
                pubkey_str,
                {"mint": token_mint},
                {"encoding": "jsonParsed"}
            ]
        }
        try:
            async with session.post(self.rpc_url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                data = await resp.json()
                accounts = data.get("result", {}).get("value", [])
                if not accounts:
                    return {"ui_amount": 0.0, "raw_amount": 0, "decimals": 0}
                info = accounts[0]["account"]["data"]["parsed"]["info"]
                amount_info = info.get("tokenAmount", {})
                return {
                    "ui_amount": float(amount_info.get("uiAmount", 0) or 0),
                    "raw_amount": int(amount_info.get("amount", 0) or 0),
                    "decimals": int(amount_info.get("decimals", 0) or 0)
                }
        except Exception as e:
            logger.error("Failed to get token balance for %s (%s): %s", pubkey_str[:12], token_mint[:10], e)
            return {"ui_amount": 0.0, "raw_amount": 0, "decimals": 0}

    # ──────────────────────────────────────────────
    #  Jupiter Swaps
    # ──────────────────────────────────────────────

    async def _get_quote(self, input_mint: str, output_mint: str, amount_raw: int, slippage_bps: int = 250) -> dict | None:
        """Get best routing quote from Jupiter."""
        session = await self._get_session()
        for base_url in JUPITER_API_URLS:
            url = f"{base_url}/quote?inputMint={input_mint}&outputMint={output_mint}&amount={amount_raw}&slippageBps={slippage_bps}"
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    logger.warning("Jupiter quote HTTP %d from %s", resp.status, base_url)
            except Exception as e:
                logger.warning("Jupiter quote error on %s: %s", base_url, e)
        return None

    async def _build_swap_tx(self, quote_resp: dict, user_pubkey: str) -> str | None:
        """Request serialized swap transaction from Jupiter."""
        session = await self._get_session()
        payload = {
            "quoteResponse": quote_resp,
            "userPublicKey": user_pubkey,
            "wrapAndUnwrapSol": True,
            "prioritizationFeeLamports": "auto"
        }
        for base_url in JUPITER_API_URLS:
            url = f"{base_url}/swap"
            try:
                async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data.get("swapTransaction")
            except Exception as e:
                logger.warning("Jupiter swap build error on %s: %s", base_url, e)
        return None

    async def _send_and_confirm(self, signed_tx_b64: str) -> str | None:
        """Broadcast signed transaction to Solana RPC and return signature."""
        session = await self._get_session()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "sendTransaction",
            "params": [
                signed_tx_b64,
                {"encoding": "base64", "skipPreflight": False, "preflightCommitment": "processed"}
            ]
        }
        try:
            async with session.post(self.rpc_url, json=payload, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                data = await resp.json()
                if "error" in data:
                    err_msg = data["error"].get("message", str(data["error"]))
                    logger.error("RPC sendTransaction error: %s", err_msg)
                    return None
                sig = data.get("result")
                return sig
        except Exception as e:
            logger.error("Failed to send transaction: %s", e)
            return None

    # ──────────────────────────────────────────────
    #  Live Buy & Sell Commands
    # ──────────────────────────────────────────────

    async def buy_token_with_sol(self, private_key_b58: str, token_mint: str,
                                 sol_amount: float, slippage_bps: int = 300) -> dict:
        """
        Execute real live buy: swap SOL -> TOKEN via Jupiter.
        Returns execution result dictionary with transaction signature.
        """
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
            user_pub = str(keypair.pubkey())

            # Check SOL balance
            balance = await self.get_sol_balance(user_pub)
            if balance < sol_amount + 0.005:  # Keep 0.005 SOL for network fees
                return {
                    "success": False,
                    "error": f"Insufficient SOL: Wallet has {balance:.4f} SOL, needs {sol_amount + 0.005:.4f} SOL (trade + fees)"
                }

            lamports = int(sol_amount * 1e9)
            logger.info("Executing LIVE BUY: Swapping %.4f SOL -> %s for wallet %s...",
                        sol_amount, token_mint[:10], user_pub[:8])

            # Step 1: Quote
            quote = await self._get_quote(SOL_MINT, token_mint, lamports, slippage_bps)
            if not quote:
                return {"success": False, "error": "No liquidity / quote route available on Jupiter"}

            out_amount = quote.get("outAmount", 0)

            # Step 2: Swap Transaction
            swap_b64 = await self._build_swap_tx(quote, user_pub)
            if not swap_b64:
                return {"success": False, "error": "Failed to build Jupiter swap transaction"}

            # Step 3: Sign
            raw_tx = base64.b64decode(swap_b64)
            tx = VersionedTransaction.from_bytes(raw_tx)
            signed_tx = VersionedTransaction(tx.message, [keypair])
            signed_b64 = base64.b64encode(bytes(signed_tx)).decode("utf-8")

            # Step 4: Broadcast
            sig = await self._send_and_confirm(signed_b64)
            if not sig:
                return {"success": False, "error": "Transaction rejected by Solana network"}

            solscan_url = f"https://solscan.io/tx/{sig}"
            logger.info("✅ LIVE BUY SUCCESSFUL! Tx: %s", solscan_url)

            return {
                "success": True,
                "signature": sig,
                "solscan_url": solscan_url,
                "input_sol": sol_amount,
                "estimated_tokens": out_amount,
                "wallet": user_pub
            }

        except Exception as e:
            logger.error("Live buy failed: %s", e, exc_info=True)
            return {"success": False, "error": str(e)}

    async def sell_token_for_sol(self, private_key_b58: str, token_mint: str,
                                 sell_ratio: float = 1.0, slippage_bps: int = 350) -> dict:
        """
        Execute real live sell: swap TOKEN -> SOL via Jupiter.
        sell_ratio: 0.40 (TP1 40%), 0.50 (TP2), or 1.0 (Full exit / Stop Loss).
        """
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
            user_pub = str(keypair.pubkey())

            # Get token balance
            token_bal = await self.get_token_balance(user_pub, token_mint)
            raw_available = token_bal.get("raw_amount", 0)
            if raw_available <= 0:
                return {"success": False, "error": "Zero token balance in wallet"}

            sell_raw = int(raw_available * sell_ratio)
            if sell_raw <= 0:
                sell_raw = raw_available

            logger.info("Executing LIVE SELL: Swapping %d / %d tokens of %s -> SOL for %s...",
                        sell_raw, raw_available, token_mint[:10], user_pub[:8])

            # Step 1: Quote
            quote = await self._get_quote(token_mint, SOL_MINT, sell_raw, slippage_bps)
            if not quote:
                return {"success": False, "error": "No liquidity route available to sell on Jupiter"}

            out_sol_lamports = int(quote.get("outAmount", 0) or 0)
            out_sol = out_sol_lamports / 1e9

            # Step 2: Swap Transaction
            swap_b64 = await self._build_swap_tx(quote, user_pub)
            if not swap_b64:
                return {"success": False, "error": "Failed to build Jupiter sell swap transaction"}

            # Step 3: Sign
            raw_tx = base64.b64decode(swap_b64)
            tx = VersionedTransaction.from_bytes(raw_tx)
            signed_tx = VersionedTransaction(tx.message, [keypair])
            signed_b64 = base64.b64encode(bytes(signed_tx)).decode("utf-8")

            # Step 4: Broadcast
            sig = await self._send_and_confirm(signed_b64)
            if not sig:
                return {"success": False, "error": "Sell transaction rejected by Solana RPC"}

            solscan_url = f"https://solscan.io/tx/{sig}"
            logger.info("✅ LIVE SELL SUCCESSFUL! Received ~%.4f SOL. Tx: %s", out_sol, solscan_url)

            return {
                "success": True,
                "signature": sig,
                "solscan_url": solscan_url,
                "tokens_sold_raw": sell_raw,
                "sol_received": out_sol,
                "wallet": user_pub
            }

        except Exception as e:
            logger.error("Live sell failed: %s", e, exc_info=True)
            return {"success": False, "error": str(e)}
