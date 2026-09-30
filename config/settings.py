import os
from dotenv import load_dotenv

load_dotenv()

# Telegram Bot Token (from @BotFather)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_ADMIN_CHAT_ID = int(os.getenv("TELEGRAM_ADMIN_CHAT_ID", "0"))
VIP_CHANNEL_ID = os.getenv("VIP_CHANNEL_ID", "").strip()

# Wallet & Execution Mode
TRADING_MODE = os.getenv("TRADING_MODE", "PAPER").upper()
SOLANA_WALLET_ADDRESS = os.getenv("SOLANA_WALLET_ADDRESS", "")
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY", "")
EVM_WALLET_ADDRESS = os.getenv("EVM_WALLET_ADDRESS", "")
EVM_PRIVATE_KEY = os.getenv("EVM_PRIVATE_KEY", "")

# Channels/Groups to monitor (comma-separated channel usernames or IDs)
MONITORED_CHANNELS = [ch.strip() for ch in os.getenv("MONITORED_CHANNELS", "").split(",") if ch.strip()]

# Trading Settings
PAPER_TRADING_BALANCE = float(os.getenv("PAPER_TRADING_BALANCE", "100"))
MAX_POSITION_SIZE_PCT = float(os.getenv("MAX_POSITION_SIZE_PCT", "5"))
MAX_RISK_PER_TRADE_PCT = float(os.getenv("MAX_RISK_PER_TRADE_PCT", "2"))
DEFAULT_STOP_LOSS_PCT = float(os.getenv("DEFAULT_STOP_LOSS_PCT", "12"))
DEFAULT_TAKE_PROFIT_PCT = float(os.getenv("DEFAULT_TAKE_PROFIT_PCT", "30"))
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "5"))
MIN_LIQUIDITY_USD = float(os.getenv("MIN_LIQUIDITY_USD", "10000"))

# Trailing Stop & Advanced Risk Management
TRAILING_STOP_ACTIVATION_PCT = float(os.getenv("TRAILING_STOP_ACTIVATION_PCT", "10"))
TRAILING_STOP_DISTANCE_PCT = float(os.getenv("TRAILING_STOP_DISTANCE_PCT", "5"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "8"))
POSITION_TIMEOUT_HOURS = float(os.getenv("POSITION_TIMEOUT_HOURS", "6"))

# Optimizations: Chain Filtering & Spike Protection
ALLOWED_CHAINS = os.getenv("ALLOWED_CHAINS", "solana,base,bsc,robinhood,ethereum").lower()
MAX_5M_SPIKE_PCT = float(os.getenv("MAX_5M_SPIKE_PCT", "45.0"))

# Optimizations: Trader Reputation & Cooldown
TRADER_COOLDOWN_LOSSES = int(os.getenv("TRADER_COOLDOWN_LOSSES", "2"))
TRADER_COOLDOWN_HOURS = float(os.getenv("TRADER_COOLDOWN_HOURS", "24.0"))

# Optimizations: 3-Tier Take-Profit (Scale-Out)
TIERED_TP1_PCT = float(os.getenv("TIERED_TP1_PCT", "20.0"))
TIERED_TP1_SELL_RATIO = float(os.getenv("TIERED_TP1_SELL_RATIO", "0.40"))  # Sell 40% at +20% & move SL to Breakeven
TIERED_TP2_PCT = float(os.getenv("TIERED_TP2_PCT", "45.0"))
TIERED_TP2_SELL_RATIO = float(os.getenv("TIERED_TP2_SELL_RATIO", "0.50"))  # Sell 50% of remaining (30% of total) at +45% & trail SL to +15%
TIERED_TP3_PCT = float(os.getenv("TIERED_TP3_PCT", "80.0"))               # Full TP on runner at +80% (or trail higher)

# Trader Trust Score Thresholds
MIN_SIGNALS_FOR_SCORING = int(os.getenv("MIN_SIGNALS_FOR_SCORING", "5"))
MIN_TRUST_SCORE_TO_COPY = float(os.getenv("MIN_TRUST_SCORE_TO_COPY", "60"))

# FOMO Family API (fomoapi.io)
FOMO_API_KEY = os.getenv("FOMO_API_KEY", "")
TRUST_SCORE_WIN_RATE_WEIGHT = 0.4
TRUST_SCORE_AVG_RETURN_WEIGHT = 0.3
TRUST_SCORE_CONSISTENCY_WEIGHT = 0.2
TRUST_SCORE_RECENCY_WEIGHT = 0.1

# Market Data
DEXSCREENER_API_BASE = "https://api.dexscreener.com/latest"
PRICE_CHECK_INTERVALS = [300, 900, 3600, 14400, 86400]

# Database
DATABASE_PATH = os.getenv("DATABASE_PATH", "data/fomo_bot.db")

# Chains
SUPPORTED_CHAINS = ["solana", "ethereum", "bsc", "base", "arbitrum"]
