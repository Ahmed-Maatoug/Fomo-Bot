# 🚀 FOMO Copy Trading Bot

A smart Telegram copy-trading bot that monitors elite traders, analyzes their performance, and automatically paper-trades only from proven profitable traders.

## How It Works

```
Telegram Channels → Signal Parser → Safety Check → Trader Scoring → Risk Management → Paper Trade
```

1. **📡 Monitors** Telegram channels where traders post calls
2. **🔍 Parses** contract addresses, token symbols, buy/sell signals from messages
3. **🛡️ Checks safety** — honeypot detection & liquidity check via GoPlus + DexScreener
4. **📊 Scores traders** — tracks every call's outcome at 5min, 15min, 1h, 4h, 24h
5. **🎯 Only copies** traders with trust score ≥ 60 (after 5+ tracked signals)
6. **💰 Paper trades** with dynamic position sizing, stop loss & take profit

## Quick Start

### 1. Install Dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure Environment

Copy `.env.example` to `.env` and fill in your credentials:

```bash
cp .env.example .env
```

You need:
- **Telegram API credentials** — Get from https://my.telegram.org/apps
- **Telegram Bot Token** — Create a bot via [@BotFather](https://t.me/BotFather)
- **Your Chat ID** — Get from [@userinfobot](https://t.me/userinfobot)

### 3. Run the Bot

```bash
python main.py
```

On first run, Telethon will ask for your phone number and a verification code to connect to Telegram.

## Bot Commands

| Command | Description |
|---------|-------------|
| `/start` | Welcome message & overview |
| `/status` | Bot uptime, channels monitored, signals tracked |
| `/portfolio` | Balance, PnL, win rate |
| `/positions` | Open positions with entry price, SL/TP |
| `/trades` | Recent trade history |
| `/pnl` | Detailed profit/loss breakdown |
| `/traders` | All tracked traders with trust scores |
| `/leaderboard` | Top traders ranked by performance |

## Trust Score System

Each trader gets a score from 0-100 based on:

| Component | Weight | How It Works |
|-----------|--------|--------------|
| Win Rate | 40% | % of signals profitable at 1h |
| Avg Return | 30% | Average return normalized to 0-100 |
| Consistency | 20% | Lower variance = higher score |
| Recency | 10% | Recent activity weighted more |

- Traders need **≥ 5 tracked signals** to get a score
- Score **≥ 60** required to copy trades
- Position size scales with confidence (60-70: 40%, 70-80: 60%, 80-90: 80%, 90+: 100%)

## Risk Management

- **Max 10 open positions** at any time
- **Position size**: 2-5% of balance, scaled by trader trust score
- **Dynamic Stop Loss**: -10% (high trust) to -18% (low trust)
- **Dynamic Take Profit**: +25% (low trust) to +50% (high trust)
- **No duplicate positions** on the same token
- **Honeypot protection** — tokens flagged by GoPlus are rejected
- **Minimum liquidity** — tokens with < $10k liquidity are rejected
- **Slippage simulation** — 0.5-2% applied to entry price for realism

## Project Structure

```
FOMO trading bot/
├── main.py                    # Entry point
├── requirements.txt           # Dependencies
├── .env.example               # Environment template
├── config/
│   └── settings.py            # Configuration
├── database/
│   └── db.py                  # SQLite database (async)
├── core/
│   ├── signal_listener.py     # Telegram channel monitor
│   ├── signal_parser.py       # Extract signals from messages
│   ├── market_data.py         # DexScreener price feeds
│   ├── token_checker.py       # GoPlus safety checks
│   ├── trader_scorer.py       # Trust score calculator
│   ├── risk_manager.py        # Position sizing & risk rules
│   ├── copy_engine.py         # Main orchestrator
│   └── paper_trader.py        # Simulated trading engine
└── bot/
    └── telegram_bot.py        # Your Telegram dashboard
```

## Supported Chains

- **Solana** (primary — where the FOMO lives)
- Ethereum, BSC, Base, Arbitrum

## APIs Used (All Free)

- **DexScreener** — Real-time token prices & liquidity
- **GoPlus Security** — Honeypot & contract risk detection
- **Telegram MTProto** — Channel message monitoring (Telethon)
- **Telegram Bot API** — Your control dashboard

## ⚠️ Disclaimer

This bot is for **educational purposes and paper trading only**. Cryptocurrency trading involves significant risk. Past performance of tracked traders does not guarantee future results. Always do your own research before trading with real money.
