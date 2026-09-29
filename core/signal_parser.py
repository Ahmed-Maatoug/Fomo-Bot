import re
import logging

logger = logging.getLogger(__name__)

class SignalParser:
    def __init__(self):
        # Patterns
        self.solana_pattern = re.compile(r'\b[1-9A-HJ-NP-Za-km-z]{32,44}\b')
        self.evm_pattern = re.compile(r'\b0x[a-fA-F0-9]{40}\b')
        
        self.symbol_pattern = re.compile(r'\$([A-Za-z0-9]+)\b')
        
        self.dexscreener_url_pattern = re.compile(r'https?://(?:www\.)?dexscreener\.com/([a-zA-Z0-9_-]+)/([a-zA-Z0-9]+)')
        self.pumpfun_url_pattern = re.compile(r'https?://(?:www\.)?pump\.fun/([1-9A-HJ-NP-Za-km-z]{32,44})')
        self.birdeye_url_pattern = re.compile(r'https?://(?:www\.)?birdeye\.so/token/([a-zA-Z0-9_]+)')
        
        self.sell_keywords = ['sell', 'dump', 'exit', 'take profit']
        
        self.tp_pattern = re.compile(r'(?:tp|take profit|target)[:\s]*([0-9]+(?:\.[0-9]+)?)\s*x?', re.IGNORECASE)
        self.sl_pattern = re.compile(r'(?:sl|stop loss|stop)[:\s]*([0-9]+(?:\.[0-9]+)?)\s*x?', re.IGNORECASE)

    def parse_message(self, message_text: str) -> dict | None:
        address = self.extract_contract_address(message_text)
        if not address:
            return None
            
        chain = self.detect_chain(address)
        symbol = self.extract_token_symbol(message_text)
        action = self.detect_action(message_text)
        
        tp_match = self.tp_pattern.search(message_text)
        sl_match = self.sl_pattern.search(message_text)
        
        take_profit = float(tp_match.group(1)) if tp_match else None
        stop_loss = float(sl_match.group(1)) if sl_match else None
        
        # Override chain if found in URL (e.g. dexscreener)
        url_match = self.dexscreener_url_pattern.search(message_text)
        if url_match:
            chain = url_match.group(1)
            
        return {
            "token_address": address,
            "token_symbol": symbol,
            "chain": chain,
            "action": action,
            "take_profit": take_profit,
            "stop_loss": stop_loss
        }

    def detect_chain(self, address: str) -> str:
        if address.startswith('0x'):
            return 'ethereum' # Default to eth for EVM
        return 'solana'

    def extract_contract_address(self, text: str) -> str | None:
        # Check URLs first
        ds_match = self.dexscreener_url_pattern.search(text)
        if ds_match:
            return ds_match.group(2)
            
        pf_match = self.pumpfun_url_pattern.search(text)
        if pf_match:
            return pf_match.group(1)
            
        be_match = self.birdeye_url_pattern.search(text)
        if be_match:
            return be_match.group(1)
            
        # Raw EVM
        evm_match = self.evm_pattern.search(text)
        if evm_match:
            return evm_match.group(0)
            
        # Raw Solana
        sol_match = self.solana_pattern.search(text)
        if sol_match:
            return sol_match.group(0)
            
        return None

    def extract_token_symbol(self, text: str) -> str | None:
        match = self.symbol_pattern.search(text)
        if match:
            return match.group(1).upper()
            
        # Fallback for TICKER/SOL or similar
        pair_match = re.search(r'\b([A-Z0-9]+)/(?:SOL|ETH|WETH|USDC|USDT)\b', text)
        if pair_match:
            return pair_match.group(1)
            
        return None

    def detect_action(self, text: str) -> str:
        text_lower = text.lower()
        if any(kw in text_lower for kw in self.sell_keywords):
            return "SELL"
        return "BUY"
