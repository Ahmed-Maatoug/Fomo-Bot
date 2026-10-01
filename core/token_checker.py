import logging
import aiohttp
from core.market_data import MarketData
from config import settings

logger = logging.getLogger(__name__)

class TokenChecker:
    def __init__(self, market_data: MarketData):
        self.market_data = market_data
    
    async def check_token_safety(self, token_address: str, chain: str = "solana") -> dict:
        is_safe = True
        is_honeypot = False
        honeypot_reason = ""
        risk_level = "LOW"
        reasons = []
        liquidity_usd = 0.0
        
        # 1. Check DexScreener for liquidity
        price_data = await self.market_data.get_token_price(token_address, chain)
        if price_data:
            liquidity_usd = price_data.get("liquidity_usd", 0)
            if liquidity_usd < settings.MIN_LIQUIDITY_USD:
                risk_level = "HIGH"
                is_safe = False
                reasons.append(f"Low liquidity: ${liquidity_usd:.2f} < ${settings.MIN_LIQUIDITY_USD}")
        else:
            risk_level = "HIGH"
            is_safe = False
            reasons.append("No price data found on DexScreener")
            
        # 2. Check RugCheck for Solana or GoPlus for EVM
        try:
            headers = {"Accept-Encoding": "gzip, deflate", "User-Agent": "Mozilla/5.0"}
            connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver(), ssl=True)
            async with aiohttp.ClientSession(connector=connector, headers=headers) as session:
                if chain == "solana":
                    # RugCheck API - the premier Solana anti-rug scanner
                    rc_url = f"https://api.rugcheck.xyz/v1/tokens/{token_address}/report/summary"
                    try:
                        async with session.get(rc_url, timeout=aiohttp.ClientTimeout(total=8)) as rc_resp:
                            if rc_resp.status == 200:
                                rc_data = await rc_resp.json()
                                rc_score = rc_data.get("score", 0)
                                rc_risks = rc_data.get("risks", []) or []

                                # Check for high overall risk score (> 2500 is dangerous)
                                if rc_score > 2500:
                                    risk_level = "HIGH"
                                    is_safe = False
                                    reasons.append(f"High RugCheck risk score: {rc_score}")

                                # Inspect specific critical risk items
                                for r in rc_risks:
                                    r_level = (r.get("level") or "").lower()
                                    r_name = r.get("name") or ""
                                    r_desc = r.get("description") or ""

                                    # Danger-level flags: Freeze authority, Mint authority, Unlocked LP
                                    if r_level == "danger":
                                        is_safe = False
                                        risk_level = "HIGH"
                                        reasons.append(f"Rug Danger: {r_name} ({r_desc})")
                                        if "freeze" in r_name.lower() or "freeze" in r_desc.lower():
                                            is_honeypot = True
                                            honeypot_reason = "Freeze authority enabled (creator can freeze funds)"
                                        elif "mint" in r_name.lower():
                                            honeypot_reason = "Mint authority enabled (creator can dump infinite tokens)"

                                    elif r_level == "warn":
                                        if risk_level != "HIGH":
                                            risk_level = "MEDIUM"
                                        reasons.append(f"Rug Warn: {r_name}")
                            else:
                                logger.debug("RugCheck HTTP %d for %s (token may be brand new)", rc_resp.status, token_address[:10])
                    except Exception as e:
                        logger.warning("RugCheck check exception: %s", e)

                    # Also check GoPlus Solana API as backup
                    gp_url = f"https://api.gopluslabs.io/api/v1/solana/token_security/{token_address}"
                    try:
                        async with session.get(gp_url, timeout=aiohttp.ClientTimeout(total=6)) as gp_resp:
                            if gp_resp.status == 200:
                                gp_data = await gp_resp.json()
                                result = gp_data.get("result", {})
                                if isinstance(result, dict):
                                    if str(result.get("is_honeypot", "0")) == "1" or str(result.get("is_freezable", "0")) == "1":
                                        is_safe = False
                                        is_honeypot = True
                                        risk_level = "HIGH"
                                        honeypot_reason = "Honeypot or Freezable token detected"
                                        reasons.append(honeypot_reason)
                    except Exception:
                        pass

                else:
                    # EVM Token Security via GoPlus
                    chain_id_map = {"ethereum": "1", "bsc": "56", "base": "8453", "arbitrum": "42161"}
                    chain_id = chain_id_map.get(chain, "1")
                    url = f"https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={token_address}"
                    
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as response:
                        if response.status == 200:
                            data = await response.json()
                            result = data.get("result", {})
                            token_info = result.get(token_address.lower(), result)
                            
                            if isinstance(token_info, dict):
                                is_hp = str(token_info.get("is_honeypot", "0")) == "1"
                                if is_hp:
                                    is_honeypot = True
                                    is_safe = False
                                    risk_level = "HIGH"
                                    honeypot_reason = "Token is a honeypot"
                                    reasons.append("Honeypot detected")
                                    
                                buy_tax = float(token_info.get("buy_tax", 0) or 0) * 100
                                sell_tax = float(token_info.get("sell_tax", 0) or 0) * 100
                                is_open_source = str(token_info.get("is_open_source", "1")) == "1"
                                
                                if sell_tax > 10:
                                    risk_level = "HIGH"
                                    is_safe = False
                                    reasons.append(f"High sell tax: {sell_tax}%")
                                elif sell_tax > 5:
                                    risk_level = max(risk_level, "MEDIUM") if risk_level != "HIGH" else "HIGH"
                                    reasons.append(f"Medium sell tax: {sell_tax}%")
                                    
                                if not is_open_source:
                                    risk_level = max(risk_level, "MEDIUM") if risk_level != "HIGH" else "HIGH"
                                    reasons.append("Contract not open source")
                        else:
                            logger.warning("GoPlus API error: %d", response.status)
                            risk_level = max(risk_level, "MEDIUM") if risk_level != "HIGH" else "HIGH"
                            reasons.append("GoPlus API check failed")
        except Exception as e:
            logger.error("Error checking token safety: %s", e)
            risk_level = max(risk_level, "MEDIUM") if risk_level != "HIGH" else "HIGH"
            reasons.append("Error connecting to Security APIs")
            
        return {
            "is_safe": is_safe,
            "is_honeypot": is_honeypot,
            "honeypot_reason": honeypot_reason,
            "liquidity_usd": liquidity_usd,
            "has_sufficient_liquidity": liquidity_usd >= settings.MIN_LIQUIDITY_USD,
            "risk_level": risk_level,
            "reasons": reasons
        }
        
    async def close(self) -> None:
        pass
