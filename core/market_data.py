import aiohttp
import asyncio
import logging

logger = logging.getLogger(__name__)

class MarketData:
    def __init__(self):
        self.session = None

    async def _get_session(self):
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        return self.session

    async def get_token_price(self, token_address: str, chain: str = "solana") -> dict | None:
        try:
            session = await self._get_session()
            # Add small delay for rate limit
            await asyncio.sleep(0.1)
            
            url = f"https://api.dexscreener.com/latest/dex/tokens/{token_address}"
            async with session.get(url) as response:
                if response.status != 200:
                    logger.error(f"DexScreener API error: {response.status}")
                    return None
                    
                data = await response.json()
                pairs = data.get("pairs", [])
                if not pairs:
                    return None
                
                # Filter by chain and sort by liquidity
                chain_pairs = [p for p in pairs if p.get("chainId") == chain]
                if not chain_pairs:
                    return None
                    
                best_pair = max(chain_pairs, key=lambda x: x.get("liquidity", {}).get("usd", 0))
                
                price_change = best_pair.get("priceChange", {})
                return {
                    "price_usd": float(best_pair.get("priceUsd", 0) or 0),
                    "price_change_5m": float(price_change.get("m5", 0) or 0),
                    "price_change_1h": float(price_change.get("h1", 0) or 0),
                    "price_change_24h": float(price_change.get("h24", 0) or 0),
                    "volume_24h": float(best_pair.get("volume", {}).get("h24", 0) or 0),
                    "liquidity_usd": float(best_pair.get("liquidity", {}).get("usd", 0) or 0),
                    "pair_address": best_pair.get("pairAddress"),
                    "dex": best_pair.get("dexId"),
                    "symbol": best_pair.get("baseToken", {}).get("symbol"),
                    "name": best_pair.get("baseToken", {}).get("name")
                }
                
        except Exception as e:
            logger.error(f"Error fetching token price: {e}")
            return None

    async def get_token_info(self, token_address: str, chain: str = "solana") -> dict | None:
        try:
            session = await self._get_session()
            await asyncio.sleep(0.1)
            
            url = f"https://api.dexscreener.com/latest/dex/tokens/{token_address}"
            async with session.get(url) as response:
                if response.status != 200:
                    logger.error(f"DexScreener API error: {response.status}")
                    return None
                    
                data = await response.json()
                return data
        except Exception as e:
            logger.error(f"Error fetching token info: {e}")
            return None

    async def close(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()
