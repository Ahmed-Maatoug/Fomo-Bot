"""
FOMO Copy Trading Bot — Solana Live DEX Execution Engine
Executes real on-chain swaps via Jupiter Aggregator API v1 with automatic slippage and signing.
"""

import os
import asyncio
import base64
import logging
import aiohttp
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction
from solders.system_program import transfer, TransferParams
from solders.message import MessageV0
from solders.hash import Hash
import base58

logger = logging.getLogger("FOMO.SolanaLive")

JUPITER_API_URLS = [
    "https://api.jup.ag/swap/v1",
    "https://public.jupiterapi.com",
]
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
DEFAULT_RPCS = [
    "https://api.mainnet-beta.solana.com",
    "https://api.mainnet.solana.com",
]


def get_associated_token_address(wallet_address: str, token_mint: str) -> str:
    """Derive Associated Token Account (ATA) address using solders."""
    try:
        wallet_pubkey = Pubkey.from_string(wallet_address.strip())
        mint_pubkey = Pubkey.from_string(token_mint.strip())
        spl_token_program = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
        ata_program = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
        seeds = [bytes(wallet_pubkey), bytes(spl_token_program), bytes(mint_pubkey)]
        ata, _ = Pubkey.find_program_address(seeds, ata_program)
        return str(ata)
    except Exception as e:
        logger.debug("Could not derive ATA for %s / %s: %s", wallet_address[:8], token_mint[:8], e)
        return ""


class SolanaLiveTrader:
    """Handles real on-chain Solana swaps for copy-trading using Jupiter Aggregator."""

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
        self.rpc_url = self.rpc_urls[0]
        self._session = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver(), ssl=True)
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                    "User-Agent": "FOMO-Live-Bot/1.0"
                }
            )
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    # ──────────────────────────────────────────────
    #  Balances
    # ──────────────────────────────────────────────

    async def get_sol_balance(self, pubkey_str: str) -> float:
        """Fetch native SOL balance in SOL units with multi-RPC failover."""
        session = await self._get_session()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getBalance",
            "params": [pubkey_str]
        }
        for endpoint in self.rpc_urls:
            try:
                async with session.post(endpoint, json=payload, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        result = data.get("result")
                        if isinstance(result, dict):
                            lamports = result.get("value", 0) or 0
                            return float(lamports) / 1e9
                        elif isinstance(result, (int, float)):
                            return float(result) / 1e9
            except Exception as e:
                logger.warning("RPC %s get_sol_balance error for %s: %s", endpoint[:30], pubkey_str[:12], e)
        return 0.0

    async def get_usdc_balance(self, pubkey_str: str) -> float:
        """Fetch USDC SPL token balance."""
        tok = await self.get_token_balance(pubkey_str, USDC_MINT)
        return float(tok.get("ui_amount", 0.0) or 0.0)

    async def get_token_balance(self, pubkey_str: str, token_mint: str) -> dict:
        """Fetch SPL token balance (uiAmount, rawAmount, decimals) with ATA lookup & multi-RPC failover."""
        session = await self._get_session()

        # Step 1: Direct ATA balance lookup (fastest, lightest, avoids indexer limits)
        ata = get_associated_token_address(pubkey_str, token_mint)
        if ata:
            payload_ata = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getTokenAccountBalance",
                "params": [ata]
            }
            for endpoint in self.rpc_urls:
                try:
                    async with session.post(endpoint, json=payload_ata, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            result = data.get("result")
                            if isinstance(result, dict) and "value" in result:
                                val = result["value"]
                                return {
                                    "ui_amount": float(val.get("uiAmount", 0.0) or 0.0),
                                    "raw_amount": int(val.get("amount", 0) or 0),
                                    "decimals": int(val.get("decimals", 0) or 0)
                                }
                except Exception as e:
                    logger.debug("RPC %s getTokenAccountBalance error: %s", endpoint[:30], e)

        # Step 2: Fallback to getTokenAccountsByOwner across RPCs
        payload_owner = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTokenAccountsByOwner",
            "params": [
                pubkey_str,
                {"mint": token_mint},
                {"encoding": "jsonParsed"}
            ]
        }
        for endpoint in self.rpc_urls:
            try:
                async with session.post(endpoint, json=payload_owner, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        result = data.get("result")
                        if isinstance(result, dict):
                            accounts = result.get("value", [])
                            if accounts:
                                info = accounts[0]["account"]["data"]["parsed"]["info"]
                                amount_info = info.get("tokenAmount", {})
                                return {
                                    "ui_amount": float(amount_info.get("uiAmount", 0.0) or 0.0),
                                    "raw_amount": int(amount_info.get("amount", 0) or 0),
                                    "decimals": int(amount_info.get("decimals", 0) or 0)
                                }
            except Exception as e:
                logger.warning("RPC %s getTokenAccountsByOwner error: %s", endpoint[:30], e)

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
        """Broadcast signed transaction to Solana RPC and return signature (with multi-RPC failover)."""
        session = await self._get_session()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "sendTransaction",
            "params": [
                signed_tx_b64,
                {
                    "encoding": "base64",
                    "skipPreflight": True,
                    "preflightCommitment": "processed",
                    "maxRetries": 3
                }
            ]
        }
        for endpoint in self.rpc_urls:
            try:
                async with session.post(endpoint, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    data = await resp.json()
                    if "error" in data:
                        err_msg = data["error"].get("message", str(data["error"]))
                        logger.warning("RPC %s sendTransaction error: %s", endpoint[:30], err_msg)
                        continue
                    sig = data.get("result")
                    if sig:
                        return sig
            except Exception as e:
                logger.warning("Failed to send transaction to %s: %s", endpoint[:30], e)
        return None

    # ──────────────────────────────────────────────
    #  Live Buy & Sell Commands (Dual-Currency: USDC + SOL)
    # ──────────────────────────────────────────────

    async def buy_token(self, private_key_b58: str, token_mint: str,
                        amount_usd: float, slippage_bps: int = 300, sol_price: float = 117.0) -> dict:
        """
        Universal Live Buy:
        Supports BOTH USDC and SOL seamlessly:
        - If wallet holds USDC (>= $2.0) and SOL for gas: swaps USDC -> TOKEN via Jupiter!
        - If wallet holds SOL: swaps SOL -> TOKEN via Jupiter!
        """
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
            user_pub = str(keypair.pubkey())

            sol_bal = await self.get_sol_balance(user_pub)
            usdc_bal = await self.get_usdc_balance(user_pub)

            # Gas Check: Solana strictly requires native SOL to pay validator gas fees
            if sol_bal < 0.0015:
                return {
                    "success": False,
                    "error": (
                        f"Wallet has {sol_bal:.6f} SOL and ${usdc_bal:.2f} USDC. "
                        f"On Solana, all swaps require a tiny amount of native SOL for network gas fees. "
                        f"Please keep at least 0.005 SOL (~$0.60) in the wallet for transaction fees."
                    )
                }

            # Decide asset: prioritize USDC if wallet has USDC (>= $2.0), or if SOL balance is too low for trade
            use_usdc = (usdc_bal >= 2.0) and (usdc_bal >= amount_usd or sol_bal < 0.02)
            if use_usdc:
                input_mint = USDC_MINT
                input_amount = min(max(amount_usd, 2.0), usdc_bal)
                raw_amount = int(round(input_amount * 1e6))
                curr_name = "USDC"
                logger.info("Executing LIVE USDC BUY: Swapping $%.2f USDC -> %s for wallet %s...",
                            input_amount, token_mint[:10], user_pub[:8])
            else:
                input_mint = SOL_MINT
                sol_to_spend = round(amount_usd / sol_price, 4) if sol_price > 0 else 0.05
                max_spendable_sol = max(0.0, sol_bal - 0.003)
                sol_to_spend = max(0.015, min(sol_to_spend, max_spendable_sol, 0.20))
                if sol_bal < sol_to_spend + 0.003:
                    return {
                        "success": False,
                        "error": (
                            f"Insufficient balance: Wallet has {sol_bal:.4f} SOL and ${usdc_bal:.2f} USDC. "
                            f"Needs at least ${amount_usd:.2f} USDC or {sol_to_spend + 0.003:.4f} SOL for this trade."
                        )
                    }
                input_amount = sol_to_spend
                raw_amount = int(round(sol_to_spend * 1e9))
                curr_name = "SOL"
                logger.info("Executing LIVE SOL BUY: Swapping %.4f SOL -> %s for wallet %s...",
                            sol_to_spend, token_mint[:10], user_pub[:8])

            # Step 1: Quote
            quote = await self._get_quote(input_mint, token_mint, raw_amount, slippage_bps)
            if not quote:
                return {"success": False, "error": f"No liquidity / quote route available on Jupiter from {curr_name}"}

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
            logger.info("✅ LIVE BUY SUCCESSFUL via %s! Tx: %s", curr_name, solscan_url)

            return {
                "success": True,
                "signature": sig,
                "solscan_url": solscan_url,
                "currency_used": curr_name,
                "input_amount": input_amount,
                "estimated_tokens": out_amount,
                "wallet": user_pub
            }
        except Exception as e:
            logger.error("Live buy failed: %s", e, exc_info=True)
            return {"success": False, "error": str(e)}

    async def buy_token_with_sol(self, private_key_b58: str, token_mint: str,
                                 sol_amount: float, slippage_bps: int = 300) -> dict:
        """Alias for backward compatibility."""
        return await self.buy_token(private_key_b58, token_mint, amount_usd=sol_amount * 117.0, slippage_bps=slippage_bps)

    async def sell_token_for_sol(self, private_key_b58: str, token_mint: str,
                                 sell_ratio: float = 1.0, slippage_bps: int = 350) -> dict:
        """
        Execute real live sell: swap TOKEN -> USDC via Jupiter.
        sell_ratio: 0.40 (TP1 40%), 0.50 (TP2), or 1.0 (Full exit / Stop Loss).
        Sells into USDC (not SOL) since Kevin's capital is denominated in USDC.
        """
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
            user_pub = str(keypair.pubkey())

            # Get token balance — try both SPL Token and Token-2022 programs with retry
            raw_available = 0
            for attempt in range(3):
                token_bal = await self.get_token_balance(user_pub, token_mint)
                raw_available = token_bal.get("raw_amount", 0)

                # If standard SPL Token returned 0, try Token-2022 ATA
                if raw_available <= 0:
                    try:
                        token2022_program = Pubkey.from_string("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
                        wallet_pubkey = Pubkey.from_string(user_pub.strip())
                        mint_pubkey = Pubkey.from_string(token_mint.strip())
                        seeds = [bytes(wallet_pubkey), bytes(token2022_program), bytes(mint_pubkey)]
                        ata_program = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
                        ata2022, _ = Pubkey.find_program_address(seeds, ata_program)
                        session = await self._get_session()
                        payload = {
                            "jsonrpc": "2.0", "id": 1,
                            "method": "getTokenAccountBalance",
                            "params": [str(ata2022)]
                        }
                        for endpoint in self.rpc_urls:
                            try:
                                async with session.post(endpoint, json=payload, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                                    if resp.status == 200:
                                        data = await resp.json()
                                        result = data.get("result")
                                        if isinstance(result, dict) and "value" in result:
                                            val = result["value"]
                                            raw_available = int(val.get("amount", 0) or 0)
                                            if raw_available > 0:
                                                logger.info("Found %d tokens via Token-2022 ATA for %s", raw_available, token_mint[:10])
                                                break
                            except Exception:
                                pass
                    except Exception as e:
                        logger.debug("Token-2022 ATA lookup failed: %s", e)

                if raw_available > 0:
                    break
                if attempt < 2:
                    logger.debug("Token balance not visible yet on RPC, retrying in 1.5s (attempt %d/3)...", attempt + 1)
                    await asyncio.sleep(1.5)

            if raw_available <= 0:
                return {"success": False, "error": "Zero token balance in wallet (checked both SPL Token and Token-2022 after 3 retries)"}

            sell_raw = int(raw_available * sell_ratio)
            if sell_raw <= 0:
                sell_raw = raw_available

            logger.info("Executing LIVE SELL: Swapping %d / %d tokens of %s -> USDC for %s...",
                        sell_raw, raw_available, token_mint[:10], user_pub[:8])

            # Step 1: Quote — sell TOKEN -> USDC (preserves capital in USDC)
            quote = await self._get_quote(token_mint, USDC_MINT, sell_raw, slippage_bps)
            if not quote:
                # Fallback: try TOKEN -> SOL if no USDC route exists
                logger.info("No USDC route for %s, falling back to SOL exit...", token_mint[:10])
                quote = await self._get_quote(token_mint, SOL_MINT, sell_raw, slippage_bps)
                if not quote:
                    return {"success": False, "error": "No liquidity route available to sell on Jupiter (tried USDC and SOL)"}

            out_amount = int(quote.get("outAmount", 0) or 0)
            output_mint = quote.get("outputMint", USDC_MINT)
            if output_mint == USDC_MINT:
                out_display = f"${out_amount / 1e6:.2f} USDC"
            else:
                out_display = f"{out_amount / 1e9:.4f} SOL"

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
            logger.info("✅ LIVE SELL SUCCESSFUL! Received %s. Tx: %s", out_display, solscan_url)

            return {
                "success": True,
                "signature": sig,
                "solscan_url": solscan_url,
                "tokens_sold_raw": sell_raw,
                "sol_received": out_amount / 1e9 if output_mint != USDC_MINT else 0,
                "usdc_received": out_amount / 1e6 if output_mint == USDC_MINT else 0,
                "wallet": user_pub
            }

        except Exception as e:
            logger.error("Live sell failed: %s", e, exc_info=True)
            return {"success": False, "error": str(e)}

    # ──────────────────────────────────────────────
    #  Withdraw / Transfer SOL
    # ──────────────────────────────────────────────

    async def transfer_sol(self, private_key_b58: str, destination_address: str, sol_amount: float) -> dict:
        """
        Transfer native SOL from wallet to destination_address.
        Keeps 0.002 SOL for transaction fee if withdrawing full balance.
        """
        try:
            keypair = Keypair.from_base58_string(private_key_b58)
            user_pub = keypair.pubkey()
            dest_pub = Pubkey.from_string(destination_address.strip())

            # Check current balance
            balance = await self.get_sol_balance(str(user_pub))
            fee_reserve = 0.002
            if balance <= fee_reserve:
                return {"success": False, "error": f"Insufficient SOL for gas fees (balance: {balance:.4f} SOL)"}

            # If sol_amount <= 0 or exceeds available, clamp to available minus fee
            max_withdrawable = balance - fee_reserve
            if sol_amount <= 0 or sol_amount > max_withdrawable:
                sol_to_send = max_withdrawable
            else:
                sol_to_send = sol_amount

            if sol_to_send <= 0:
                return {"success": False, "error": "Amount too small to send after gas fee reserve"}

            lamports = int(round(sol_to_send * 1e9))

            # Fetch recent blockhash from RPC with failover
            session = await self._get_session()
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getLatestBlockhash",
                "params": [{"commitment": "confirmed"}]
            }
            blockhash_str = None
            for endpoint in self.rpc_urls:
                try:
                    async with session.post(endpoint, json=payload, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            blockhash_str = data.get("result", {}).get("value", {}).get("blockhash")
                            if blockhash_str:
                                break
                except Exception as e:
                    logger.warning("RPC %s getLatestBlockhash error: %s", endpoint[:30], e)

            if not blockhash_str:
                return {"success": False, "error": "Failed to get recent blockhash from Solana network"}

            ix = transfer(TransferParams(from_pubkey=user_pub, to_pubkey=dest_pub, lamports=lamports))
            msg = MessageV0.try_compile(
                payer=user_pub,
                instructions=[ix],
                address_lookup_table_accounts=[],
                recent_blockhash=Hash.from_string(blockhash_str)
            )
            tx = VersionedTransaction(msg, [keypair])
            signed_b64 = base64.b64encode(bytes(tx)).decode("utf-8")

            sig = await self._send_and_confirm(signed_b64)
            if not sig:
                return {"success": False, "error": "Solana RPC rejected the transfer transaction"}

            solscan_url = f"https://solscan.io/tx/{sig}"
            logger.info("⚡ SOL TRANSFER SUCCESS: %.4f SOL -> %s | Tx: %s", sol_to_send, destination_address[:10], solscan_url)
            return {
                "success": True,
                "signature": sig,
                "solscan_url": solscan_url,
                "amount_sol": sol_to_send,
                "remaining_balance": max(0.0, balance - sol_to_send),
                "from_address": str(user_pub),
                "to_address": destination_address.strip()
            }
        except Exception as e:
            logger.error("transfer_sol error: %s", e, exc_info=True)
            return {"success": False, "error": str(e)}
