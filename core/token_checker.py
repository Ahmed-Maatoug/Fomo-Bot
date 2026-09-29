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
            
        # 2. Check GoPlus Security API
        try:
            headers = {"Accept-Encoding": "gzip, deflate", "User-Agent": "Mozilla/5.0"}
            async with aiohttp.ClientSession(headers=headers) as session:
                if chain == "solana":
                    url = f"https://api.gopluslabs.io/api/v1/solana/token_security/{token_address}"
                else:
                    chain_id_map = {"ethereum": "1", "bsc": "56", "base": "8453", "arbitrum": "42161"}
                    chain_id = chain_id_map.get(chain, "1")
                    url = f"https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={token_address}"
                    
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        result = data.get("result", {})
                        
                        # Handle both SOL and EVM result structures
                        token_info = result.get(token_address.lower(), result) if chain != "solana" else result
                        
                        if isinstance(token_info, dict):
                            # EVM checks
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
                        logger.warning(f"GoPlus API error: {response.status}")
                        risk_level = max(risk_level, "MEDIUM") if risk_level != "HIGH" else "HIGH"
                        reasons.append("GoPlus API check failed")
        except Exception as e:
            logger.error(f"Error checking token safety: {e}")
            risk_level = max(risk_level, "MEDIUM") if risk_level != "HIGH" else "HIGH"
            reasons.append("Error connecting to GoPlus API")
            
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
