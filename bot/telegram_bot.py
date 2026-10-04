"""
FOMO Copy Trading Bot — Telegram Control Bot
Your dashboard: manage, monitor, and control the copy trading bot via Telegram commands.
"""

import logging
from datetime import datetime, timezone

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from telegram.constants import ParseMode

from config import settings
from database.db import Database
from core.paper_trader import PaperTrader
from core.trader_scorer import TraderScorer

logger = logging.getLogger(__name__)


class TelegramControlBot:
    """
    Telegram bot interface for monitoring and controlling the FOMO Copy Trading Bot.
    Provides commands for portfolio tracking, trader analysis, and trade management.
    """

    def __init__(self, db: Database, paper_trader: PaperTrader, trader_scorer: TraderScorer):
        self.db = db
        self.paper_trader = paper_trader
        self.trader_scorer = trader_scorer
        self.app = None
        self._start_time = datetime.now(timezone.utc)
        # These will be set by main.py for test commands
        self.copy_engine = None
        self.market_data = None
        self.token_checker = None
        self.signal_parser = None
        self.risk_manager = None
        self.solana_trader = None
        self.auto_trader = None

    async def _sol_price(self) -> float:
        """
        Live SOL/USD. Replaces the hardcoded 117.0 literal that appeared in five places
        and silently mispriced every SOL-denominated figure shown to the operator.
        """
        try:
            if self.market_data:
                p = await self.market_data.get_sol_price_usd()
                if p and p > 0:
                    return float(p)
        except Exception:
            pass
        try:
            if self.solana_trader:
                p = await self.solana_trader.get_sol_price_usd()
                if p and p > 0:
                    return float(p)
        except Exception:
            pass
        return 0.0

    def set_event_callback(self):
        """
        Returns an async callback function that sends notifications
        to the admin chat when trading events occur.
        """
        async def notify_event(event: dict):
            if not self.app or not settings.TELEGRAM_ADMIN_CHAT_ID:
                return

            action = event.get("action", "")
            token = event.get("token_symbol", "???")
            trader = event.get("trader_name", "Unknown")
            details = event.get("details", "")

            if action == "TRADE_OPENED":
                if event.get("action") == "COPY_FAILURE":
                    await self.notify_admin(
                        "\U0001F6A8 <b>Copy step is failing</b>\n\n"
                        f"{event.get('details', '')}\n\n"
                        "<i>Every signal is being lost until this is fixed.</i>"
                    )
                    return

                is_live = bool(event.get("tx_hash") or settings.TRADING_MODE == "LIVE")
                price = event.get("entry_price", 0)
                size = event.get("position_size", 0)
                score = event.get("trust_score", 0)
                title = "⚡ <b>LIVE ON-CHAIN TRADE OPENED</b>" if is_live else "📈 <b>PAPER TRADE OPENED</b>"

                solscan_line = ""
                if event.get("tx_hash"):
                    solscan_line = f"\n🔗 <b>Solscan:</b> <a href=\"https://solscan.io/tx/{event['tx_hash']}\">View on Solscan</a>\n"

                msg = (
                    f"{title}\n\n"
                    f"Token: <b>{token}</b>\n"
                    f"Trader: {trader} (Score: {score:.1f})\n"
                    f"Entry: ${price:.10f}\n"
                    f"Size: ${size:.2f}\n"
                    f"{solscan_line}"
                    f"{details}"
                )
            elif action == "LIVE_ERROR":
                msg = (
                    f"⚠️ <b>LIVE SWAP NOTICE</b>\n\n"
                    f"Token: <b>{token}</b>\n"
                    f"{details}"
                )
            elif action == "REJECTED":
                emoji = "X"
                msg = (
                    f"{emoji} <b>SIGNAL REJECTED</b>\n\n"
                    f"Token: <b>{token}</b>\n"
                    f"Trader: {trader}\n"
                    f"{details}"
                )
            elif action == "TRACKED":
                emoji = "#"
                msg = (
                    f"{emoji} <b>SIGNAL TRACKED</b>\n\n"
                    f"Token: <b>{token}</b>\n"
                    f"Trader: {trader}\n"
                    f"{details}"
                )
            elif action == "TRADE_SCALE_OUT" or action.startswith("TRADE_SCALE_OUT_TP"):
                # One handler for every tier, reading TP_LADDER, so the figures quoted can
                # never drift from what the engine actually did.
                emoji = "🎯"
                pnl_pct = event.get("pnl_pct", 0)
                pnl_usd = event.get("pnl_usd", 0)
                try:
                    tier = int(action.rsplit("TP", 1)[1])
                except (ValueError, IndexError):
                    tier = 1
                ladder = settings.TP_LADDER
                idx = max(1, min(tier, len(ladder)))
                trig, bank, lock = ladder[idx - 1]
                banked_total = sum(b for _, b, _ in ladder[:idx]) * 100
                left = max(0.0, 100.0 - banked_total)

                if lock <= 0:
                    risk_line = "Stop Loss moved to <b>BREAKEVEN — this trade can no longer lose</b>."
                else:
                    risk_line = f"Stop Loss locked at <b>+{lock:.0f}% guaranteed profit</b>."

                nxt = (f"Remaining {left:.0f}% riding toward TP{idx + 1} "
                       f"(+{ladder[idx][0]:.0f}%)." if idx < len(ladder)
                       else "Final tier — position closed.")

                msg = (
                    f"{emoji} <b>TP{idx} HIT (+{trig:.0f}%)</b>\n\n"
                    f"Token: <b>{token}</b>\n"
                    f"Gain: <b>+{pnl_pct:.1f}% (+${pnl_usd:.2f})</b>\n"
                    f"Action: banked {bank * 100:.0f}% of the original position "
                    f"({banked_total:.0f}% sold in total).\n"
                    f"{risk_line}\n"
                    f"{nxt}"
                )
            elif action == "PRICE_ERROR":
                emoji = "!"
                msg = (
                    f"{emoji} <b>PRICE ERROR</b>\n\n"
                    f"Token: {event.get('token_address', '???')[:16]}...\n"
                    f"{details}"
                )
            else:
                return

            try:
                await self.app.bot.send_message(
                    chat_id=settings.TELEGRAM_ADMIN_CHAT_ID,
                    text=msg,
                    parse_mode=ParseMode.HTML
                )
            except Exception as e:
                logger.error("Failed to send admin notification: %s", e)

            # Broadcast to VIP Channel if configured
            if action == "TRADE_OPENED" and settings.VIP_CHANNEL_ID:
                token_addr = event.get("token_address", "")
                chain = event.get("chain", "solana")
                price = event.get("entry_price", 0)
                sl_pct = event.get("sl_pct", 10.0)
                chart_link = f"https://dexscreener.com/{chain}/{token_addr}" if token_addr else "https://dexscreener.com"

                convergence_badge = ""
                if event.get("is_convergence"):
                    others = ", @".join(event.get("convergence_traders", []))
                    convergence_badge = (
                        "🚨 <b>WHALE CONVERGENCE DETECTED!</b> 🚨\n"
                        f"👥 <i>Multiple elite traders in: {trader} & @{others}!</i>\n"
                        "⚡ <i>Win Probability: VERY HIGH | Position Sized Up!</i>\n"
                        "━━━━━━━━━━━━━━━━━━━━━\n"
                    )

                vip_msg = (
                    f"{convergence_badge}"
                    "🚀 <b>NEW ELITE COPY SIGNAL</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🪙 <b>Token:</b> <code>${token}</code>\n"
                    f"🌐 <b>Chain:</b> {chain.upper()}\n"
                    f"👤 <b>Elite Trader:</b> {trader}\n\n"
                    f"💰 <b>Entry Price:</b> ${price:.8f}\n"
                    f"🎯 <b>Targets:</b> TP1: +{settings.TIERED_TP1_PCT:.0f}% | TP2: +{settings.TIERED_TP2_PCT:.0f}% | TP3: +{settings.TIERED_TP3_PCT:.0f}%\n"
                    f"🛑 <b>Stop Loss:</b> -{sl_pct:.1f}%\n"
                    f"⚖️ <b>Strategy:</b> 3-Tier Scale-Out & Breakeven SL\n\n"
                    f"📍 <b>Contract Address:</b>\n<code>{token_addr}</code>\n\n"
                    f"📊 <a href=\"{chart_link}\">View Live Chart on DexScreener</a>\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    "⚡ <i>Auto-executed by FOMO AI VIP Engine</i>"
                )
                try:
                    await self.app.bot.send_message(
                        chat_id=settings.VIP_CHANNEL_ID,
                        text=vip_msg,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=False
                    )
                except Exception as e:
                    logger.error("Failed to send VIP channel signal: %s", e)

            elif action in ("TRADE_SCALE_OUT", "TRADE_SCALE_OUT_TP1") and settings.VIP_CHANNEL_ID:
                pnl_pct = event.get("pnl_pct", 0)
                pnl_usd = event.get("pnl_usd", 0)
                vip_scale = (
                    "🎯 <b>TAKE PROFIT 1 HIT (40% SECURED)!</b> 🚀\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🪙 <b>Token:</b> <code>${token}</code>\n"
                    f"📈 <b>Gain:</b> <b>+{pnl_pct:.1f}%</b> (+${pnl_usd:.2f})\n"
                    "🛡️ <b>Action:</b> 40% profit locked into cash!\n"
                    "🔒 <b>Stop Loss:</b> Moved to <b>BREAKEVEN ($0.00 RISK)</b>!\n"
                    f"🏃 <b>Next Targets:</b> TP2 (+{settings.TIERED_TP2_PCT:.0f}%) & TP3 (+{settings.TIERED_TP3_PCT:.0f}%)\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    "💎 <i>VIP members locked in risk-free profit!</i>"
                )
                try:
                    await self.app.bot.send_message(
                        chat_id=settings.VIP_CHANNEL_ID,
                        text=vip_scale,
                        parse_mode=ParseMode.HTML
                    )
                except Exception as e:
                    logger.error("Failed to send VIP scale-out TP1 notification: %s", e)

            elif action == "TRADE_SCALE_OUT_TP2" and settings.VIP_CHANNEL_ID:
                pnl_pct = event.get("pnl_pct", 0)
                pnl_usd = event.get("pnl_usd", 0)
                vip_scale = (
                    "🎯 <b>TAKE PROFIT 2 HIT (70% TOTAL SECURED)!</b> 🚀\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🪙 <b>Token:</b> <code>${token}</code>\n"
                    f"📈 <b>Gain:</b> <b>+{pnl_pct:.1f}%</b> (+${pnl_usd:.2f})\n"
                    "🛡️ <b>Action:</b> 30% more banked into cash!\n"
                    "🔒 <b>Stop Loss:</b> Trailed to <b>+15% GUARANTEED PROFIT</b>!\n"
                    f"🚀 <b>Runner:</b> Final 30% moonbag hunting TP3 (+{settings.TIERED_TP3_PCT:.0f}%+)\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    "💎 <i>VIP members enjoying guaranteed green runner!</i>"
                )
                try:
                    await self.app.bot.send_message(
                        chat_id=settings.VIP_CHANNEL_ID,
                        text=vip_scale,
                        parse_mode=ParseMode.HTML
                    )
                except Exception as e:
                    logger.error("Failed to send VIP scale-out TP2 notification: %s", e)

        return notify_event

    # ──────────────────────────────────────────────
    #  Command Handlers
    # ──────────────────────────────────────────────

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Welcome message with bot overview."""
        msg = (
            "<b>FOMO Copy Trading Bot</b>\n"
            "========================\n\n"
            "Your intelligent copy trading assistant:\n\n"
            "- Monitors elite trader channels in real-time\n"
            "- Tracks & scores each trader's performance\n"
            "- Checks token safety (anti-honeypot)\n"
            "- Only copies proven profitable traders\n"
            "- Paper trades with smart risk management\n\n"
            "========================\n"
            "Type /help to see all commands\n"
            "Type /test [token_address] to test with a real token"
        )
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """List all available commands."""
        msg = (
            "<b>Available Commands</b>\n"
            "========================\n\n"
            "<b>Dashboard:</b>\n"
            "/status - Bot status & uptime\n"
            "/portfolio - Balance, PnL, win rate\n"
            "/recap - 24h Daily Performance Recap\n"
            "/positions - Open positions with live PnL\n"
            "/close [trade_id] - Manually close an open position\n"
            "/trades - Recent trade history\n"
            "/pnl - Detailed profit/loss breakdown\n\n"
            "<b>Traders:</b>\n"
            "/traders - All tracked traders & scores\n"
            "/leaderboard - Top traders by trust score\n\n"
            "<b>Multi-Account & Withdrawals:</b>\n"
            "/wallets - List all connected trading accounts\n"
            "/addwallet [name] [chain] [addr] [capital] - Connect a new account\n"
            "/withdraw [addr] [amt] - Withdraw SOL profits on-chain\n\n"
            "<b>Testing:</b>\n"
            "/test [token_address] - Force a paper trade on a token\n"
            "/check [token_address] - Check token safety without trading\n"
            "/price [token_address] - Get current token price\n\n"
            "<b>How to test:</b>\n"
            "1. Use /test with a Solana/EVM token address\n"
            "2. Or add me as admin to a trader channel\n"
            "3. Or just paste a contract address here"
        )
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show bot status and overview."""
        try:
            uptime = datetime.now(timezone.utc) - self._start_time
            hours, remainder = divmod(int(uptime.total_seconds()), 3600)
            minutes, seconds = divmod(remainder, 60)

            signal_count = await self.db.get_signal_count()
            trader_count = await self.db.get_trader_count()
            open_trades = await self.db.get_open_trades()

            # Auto-trader stats
            auto_stats = {}
            if hasattr(self, 'auto_trader') and self.auto_trader:
                auto_stats = self.auto_trader.get_stats()

            ws_status = "LIVE" if auto_stats.get("ws_connected") else "Polling"

            # Report the REAL execution mode. This used to be the hardcoded string
            # "Autonomous Paper Trading" regardless of TRADING_MODE, which told the
            # operator their money was simulated while real swaps were executing.
            live = settings.TRADING_MODE == "LIVE"
            mode_line = ("\u26a1 LIVE TRADING - REAL FUNDS" if live
                         else "\U0001F4DD PAPER TRADING - simulated")

            halted = await self.db.is_halted()
            halt_line = ""
            if halted:
                reason = await self.db.get_state("halt_reason", "")
                halt_line = f"\U0001F6D1 <b>HALTED</b> - {reason}\n   <i>/resume to re-enable</i>\n"

            msg = (
                "<b>FOMO Copy Trading Bot</b>\n"
                "========================\n\n"
                f"Uptime: {hours}h {minutes}m {seconds}s\n"
                f"Mode: <b>{mode_line}</b>\n"
                f"{halt_line}\n"
                f"<b>FOMO Connection:</b>\n"
                f"Elite traders: {auto_stats.get('elite_traders', 0)}\n"
                f"Trades detected: {auto_stats.get('trades_seen', 0)}\n"
                f"Real-time feed: {ws_status}\n"
                f"Scans completed: {auto_stats.get('scan_count', 0)}\n"
                f"Alerts seen: {auto_stats.get('alerts_seen', 0)}\n"
                f"Traders learned: {auto_stats.get('traders_resolved_cached', 0)} "
                f"(budget {auto_stats.get('resolutions_today', '-')})\n\n"
                f"<b>Trading:</b>\n"
                f"Tokens traded: {auto_stats.get('tokens_traded', 0)}\n"
                f"Open positions: {len(open_trades)}/{settings.MAX_OPEN_POSITIONS}\n"
                f"Signals recorded: {signal_count}\n"
                f"Traders tracked: {trader_count}\n"
            )

            # ---- Why no trades? ----
            # The bot once ran 48 minutes, logged 258 alerts and took 0 trades, and
            # /status could not say why. These blocks answer it: who we are allowed to
            # copy, and what every rejected signal was rejected for.
            copyable = []
            if hasattr(self, "auto_trader") and self.auto_trader:
                try:
                    _all = await self.auto_trader.copyable_traders(limit=0)
                    copyable, copyable_n = _all[:6], len(_all)
                except Exception:
                    copyable, copyable_n = [], 0

            msg += (
                f"\n<b>Trader scout:</b>\n"
                f"Closes observed: {auto_stats.get('scout_closes_observed', 0)}\n"
                f"Copyable now: <b>{copyable_n}</b>\n"
            )
            for t in copyable:
                msg += (f"  @{t['handle'][:18]} score {t['score']:.0f} "
                        f"({t['trades']} closes)\n")
            if not copyable:
                msg += ("  <i>none yet - the bot copies only traders whose closes it has "
                        f"scored above {settings.MIN_SCOUT_SCORE:.0f}, needing "
                        f"{settings.MIN_OBSERVED_SELLS}+ observed closes each.</i>\n")

            skips = auto_stats.get("skip_totals") or {}
            if skips:
                msg += "\n<b>Why signals were skipped:</b>\n"
                for reason, n in list(skips.items())[:8]:
                    msg += f"  {reason}: {n}\n"

            msg += f"\nFOMO credits today: {auto_stats.get('credits_today', '-')}\n"
            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_portfolio(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show portfolio summary or individual account portfolio."""
        try:
            # Check if user requested an individual account (e.g. /portfolio kevin)
            if context.args:
                query = " ".join(context.args).strip()
                wallet = await self.db.get_wallet_by_name(query)
                if not wallet:
                    wallets = await self.db.get_managed_wallets()
                    avail = ", ".join(w["owner_name"] for w in wallets) if wallets else "None"
                    await update.message.reply_text(
                        f"❌ Account <b>{query}</b> not found.\n\n"
                        f"Connected accounts: <b>{avail}</b>\n"
                        f"Use <code>/wallets</code> to view all accounts.",
                        parse_mode=ParseMode.HTML
                    )
                    return

                # Calculate live wallet metrics
                stats = await self.db.get_wallet_stats(wallet["id"])
                mode = (wallet.get("trading_mode") or "PAPER").upper()
                mode_badge = "⚡ LIVE TRADING (Real Funds)" if mode == "LIVE" else "📝 PAPER TRADING (Simulated)"

                # Fetch on-chain SOL & USDC balance if Solana wallet
                on_chain_str = ""
                sol_bal = None
                usdc_bal = None
                sol_usd = 0.0
                if wallet["chain"].lower() == "solana" and getattr(self, "solana_trader", None):
                    try:
                        sol_bal = await self.solana_trader.get_sol_balance(wallet["address"])
                        usdc_bal = await self.solana_trader.get_usdc_balance(wallet["address"])
                        sol_usd = (sol_bal or 0.0) * (await self._sol_price())
                        # A balance we could not READ must never render as "$0.00" — the RPC
                        # gets throttled on shared hosts, and a confident zero is exactly how
                        # an outage gets mistaken for an empty wallet.
                        sol_txt = (f"<b>{sol_bal:.4f} SOL</b> (~${sol_usd:,.2f})"
                                   if sol_bal is not None else "<i>unavailable</i>")
                        usdc_txt = (f"<b>${usdc_bal:,.2f} USDC</b>"
                                    if usdc_bal is not None else "<i>unavailable</i>")
                        on_chain_str = "💰 <b>On-Chain Funds:</b> " + sol_txt + " | " + usdc_txt + "\n"
                        if sol_bal is None or usdc_bal is None:
                            on_chain_str += ("   <i>(an RPC call failed - this is a read "
                                             "problem, not a missing balance)</i>\n")
                    except Exception:
                        pass

                pnl = stats["realized_pnl_usd"]
                pnl_sign = "+" if pnl >= 0 else ""
                allocated = wallet.get("allocated_capital", 100.0)

                # If no trades completed yet, accurately sync initial capital to real on-chain balance
                if stats["total_trades"] == 0 and usdc_bal:
                    current_funds = round(usdc_bal + sol_usd, 2)
                    if abs(current_funds - allocated) > 0.5:
                        allocated = current_funds
                        try:
                            await self.db.update_wallet_capital(wallet["id"], allocated)
                        except Exception:
                            pass

                pnl_pct = (pnl / allocated * 100) if allocated > 0 else 0.0

                short_addr = f"{wallet['address'][:6]}...{wallet['address'][-4:]}" if len(wallet['address']) > 12 else wallet['address']
                solscan_url = f"https://solscan.io/account/{wallet['address']}" if wallet['chain'].lower() == "solana" else ""

                msg = (
                    f"💼 <b>ACCOUNT PORTFOLIO: {wallet['owner_name'].upper()}</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"👤 <b>Account Owner:</b> <b>{wallet['owner_name']}</b>\n"
                    f"⚙️ <b>Execution:</b> <b>{mode_badge}</b>\n"
                    f"🔑 <b>Address:</b> <code>{short_addr}</code> "
                    + (f"(<a href=\"{solscan_url}\">Solscan</a>)\n" if solscan_url else "\n")
                    + f"{on_chain_str}"
                    f"💵 <b>Initial Capital:</b> ${allocated:,.2f}\n"
                    f"📈 <b>Realized Profit:</b> <b>{pnl_sign}${pnl:,.2f}</b> ({pnl_sign}{pnl_pct:.2f}%)\n\n"
                    "🎯 <b>Trading Performance:</b>\n"
                    f"• Completed Trades: <b>{stats['total_trades']}</b>\n"
                    f"• Win Rate: <b>{stats['win_rate']:.1f}%</b> ({stats['winning_trades']} Wins / {stats['losing_trades']} Losses)\n"
                    f"• Active Positions: <b>{stats['open_positions']} open</b>\n"
                )

                if stats.get("best_trade"):
                    bt = stats["best_trade"]
                    msg += f"• Best Trade: <b>+{bt.get('pnl_pct', 0):.1f}%</b> (${bt.get('token_symbol')})\n"

                msg += "━━━━━━━━━━━━━━━━━━━━━━━━━\n"

                # If there are open positions for this specific wallet
                if stats["open_trades"]:
                    msg += f"⏳ <b>Active Positions for {wallet['owner_name']}:</b>\n"
                    for t in stats["open_trades"]:
                        sym = t.get("token_symbol", "???")
                        entry = t.get("entry_price", 0)
                        size = t.get("position_size_usd", 0)
                        tx = t.get("tx_hash")
                        tx_link = f" (<a href=\"https://solscan.io/tx/{tx}\">Tx</a>)" if tx else ""
                        msg += f"• <b>${sym}</b> | Size: ${size:.2f} | Entry: ${entry:.8f}{tx_link}\n"
                else:
                    msg += f"⏳ <i>No active positions right now for {wallet['owner_name']}. Ready for next signal!</i>\n"

                msg += (
                    f"\n💡 <i>View active PnL:</i> <code>/positions {wallet['owner_name'].lower()}</code>\n"
                    f"💡 <i>Switch mode:</i> <code>/setmode {wallet['id']} [paper/live]</code>"
                )

                await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
                return

            # Default: Global overview
            summary = await self.paper_trader.get_portfolio_summary_async()
            pnl_sign = "+" if summary["total_pnl_usd"] >= 0 else ""

            # Check connected wallets
            wallets = await self.db.get_managed_wallets()

            msg = (
                "<b>Master Portfolio Summary</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"Balance: <b>${summary['current_balance']:,.2f}</b>\n"
                f"Initial: ${summary['initial_balance']:,.2f}\n\n"
                f"PnL: <b>{pnl_sign}${summary['total_pnl_usd']:,.2f}</b> "
                f"({pnl_sign}{summary['total_pnl_pct']:.2f}%)\n\n"
                f"Total Trades: {summary['total_trades']}\n"
                f"Winning: {summary['winning_trades']}\n"
                f"Win Rate: {summary['win_rate']:.1f}%\n\n"
                f"Open Positions: {summary['open_positions']}\n"
                f"Allocated: ${summary['allocated_capital']:,.2f}\n"
                f"Available: ${summary['current_balance']:,.2f}\n"
            )

            if wallets:
                msg += "\n━━━━━━━━━━━━━━━━━━━━━━━━━\n👤 <b>Connected Accounts:</b>\n"
                for w in wallets:
                    mode_icon = "⚡ LIVE" if (w.get("trading_mode") or "").upper() == "LIVE" else "📝 PAPER"
                    w_stats = await self.db.get_wallet_stats(w["id"])
                    w_pnl = w_stats["realized_pnl_usd"]
                    w_pnl_sign = "+" if w_pnl >= 0 else ""
                    msg += f"• <b>{w['owner_name']}</b> ({mode_icon}): PnL: {w_pnl_sign}${w_pnl:.2f}\n"

                msg += "\n💡 <i>Track an individual account:</i>\n<code>/portfolio [name]</code> (e.g. <code>/portfolio kevin</code>)"

            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.error("Portfolio command error: %s", e, exc_info=True)
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_traders(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """List all tracked traders with their scores."""
        try:
            traders = await self.db.get_all_traders()

            if not traders:
                await update.message.reply_text("No traders tracked yet. Waiting for signals...")
                return

            msg = "<b>Tracked Traders</b>\n========================\n\n"

            for i, trader in enumerate(traders[:20], 1):
                score = trader["trust_score"]
                if score >= 80:
                    badge = "[STAR]"
                elif score >= 60:
                    badge = "[OK]"
                elif score > 0:
                    badge = "[WARN]"
                else:
                    badge = "[NEW]"

                name = trader["display_name"] or trader["username"] or "Unknown"
                win_rate = 0
                if trader["total_signals"] > 0 and trader["winning_signals"] > 0:
                    win_rate = (trader["winning_signals"] / trader["total_signals"]) * 100

                msg += (
                    f"{badge} <b>{name}</b>\n"
                    f"   Score: {score:.1f} | Signals: {trader['total_signals']} | "
                    f"Win: {win_rate:.0f}% | Avg: {trader['avg_return_pct']:+.1f}%\n\n"
                )

            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_trades(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show recent trades."""
        try:
            wallet_filter = None
            if context.args:
                query = " ".join(context.args).strip()
                wallet_filter = await self.db.get_wallet_by_name(query)
                if not wallet_filter:
                    wallets = await self.db.get_managed_wallets()
                    avail = ", ".join(w["owner_name"] for w in wallets) if wallets else "None"
                    await update.message.reply_text(
                        f"❌ Account <b>{query}</b> not found.\nAvailable accounts: <b>{avail}</b>",
                        parse_mode=ParseMode.HTML
                    )
                    return

            if wallet_filter:
                trades = await self.db.get_wallet_trades(wallet_filter["id"], limit=10)
                msg = f"<b>Recent Trades for {wallet_filter['owner_name'].upper()}</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"
            else:
                trades = await self.db.get_all_trades(limit=10)
                msg = "<b>Recent Trades</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"

            if not trades:
                name_clause = f" for {wallet_filter['owner_name']}" if wallet_filter else ""
                await update.message.reply_text(f"No trades recorded{name_clause} yet.")
                return

            for trade in trades:
                status = trade["status"]
                if status == "OPEN":
                    tag = "⏳ [OPEN]"
                elif status == "CLOSED_TP":
                    tag = "🎯 [+TP]"
                elif status == "CLOSED_SL":
                    tag = "🛑 [-SL]"
                else:
                    tag = "🏁 [CLOSED]"

                pnl_str = ""
                if status != "OPEN":
                    pnl_sign = "+" if trade["pnl_usd"] >= 0 else ""
                    pnl_str = f" | PnL: {pnl_sign}${trade['pnl_usd']:.2f} ({pnl_sign}{trade['pnl_pct']:.1f}%)"

                trader_name = trade.get("display_name", "Unknown")
                tx_info = ""
                if trade.get("tx_hash"):
                    tx_info = f"\n   🔗 <a href=\"https://solscan.io/tx/{trade['tx_hash']}\">Solscan Tx</a>"

                msg += (
                    f"{tag} <b>{trade['token_symbol']}</b> ({status})\n"
                    f"   Entry: ${trade['entry_price']:.10f} | Size: ${trade['position_size_usd']:.2f}{pnl_str}\n"
                    f"   Trader: {trader_name}{tx_info}\n\n"
                )

            if not wallet_filter:
                msg += "💡 <i>Filter by account:</i> <code>/trades [name]</code> (e.g. <code>/trades kevin</code>)"

            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_pnl(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Detailed PnL breakdown."""
        try:
            stats = await self.db.get_trade_stats()
            summary = await self.paper_trader.get_portfolio_summary_async()

            pnl_sign = "+" if stats["total_pnl_usd"] >= 0 else ""

            msg = (
                "<b>PnL Breakdown</b>\n"
                "========================\n\n"
                f"Total PnL: <b>{pnl_sign}${stats['total_pnl_usd']:,.2f}</b>\n\n"
                f"Total Trades: {stats['total_trades']}\n"
                f"Winners: {stats['winning_trades']}\n"
                f"Losers: {stats['total_trades'] - stats['winning_trades']}\n"
                f"Win Rate: {stats['win_rate']:.1f}%\n\n"
                f"Best Trade: {stats['best_trade_pct']:.1f}%\n"
                f"Worst Trade: {stats['worst_trade_pct']:.1f}%\n\n"
                f"Starting Balance: ${summary['initial_balance']:,.2f}\n"
                f"Current Balance: ${summary['current_balance']:,.2f}\n"
                f"Overall Return: {summary['total_pnl_pct']:+.2f}%"
            )
            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_positions(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show current open positions with live price and real-time PnL."""
        try:
            wallet_filter = None
            if context.args:
                query = " ".join(context.args).strip()
                wallet_filter = await self.db.get_wallet_by_name(query)
                if not wallet_filter:
                    wallets = await self.db.get_managed_wallets()
                    avail = ", ".join(w["owner_name"] for w in wallets) if wallets else "None"
                    await update.message.reply_text(
                        f"❌ Account <b>{query}</b> not found.\nAvailable accounts: <b>{avail}</b>",
                        parse_mode=ParseMode.HTML
                    )
                    return

            if wallet_filter:
                positions = await self.db.get_wallet_open_positions(wallet_filter["id"])
                header = f"<b>Open Positions for {wallet_filter['owner_name'].upper()}</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"
            else:
                positions = await self.paper_trader.get_open_positions_async()
                header = "<b>Open Positions & Live PnL</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"

            if not positions:
                name_clause = f" for {wallet_filter['owner_name']}" if wallet_filter else ""
                await update.message.reply_text(f"No open positions{name_clause}. Standing by for elite signals!")
                return

            msg = header

            for pos in positions:
                trader_name = pos.get("display_name", "Unknown")
                entry = pos["entry_price"]
                sl_pct = ((pos["stop_loss_price"] - entry) / entry) * 100
                tp_pct = ((pos["take_profit_price"] - entry) / entry) * 100

                cur_price = entry
                pnl_pct = 0.0
                pnl_usd = 0.0
                if self.market_data:
                    try:
                        pinfo = await self.market_data.get_token_price(pos["token_address"], pos["chain"])
                        if pinfo and pinfo.get("price_usd", 0) > 0:
                            cur_price = pinfo["price_usd"]
                            pnl_pct = ((cur_price - entry) / entry) * 100
                            pnl_usd = pos["position_size_usd"] * (pnl_pct / 100)
                    except Exception:
                        pass

                status_emoji = "🟢 WINNING" if pnl_pct > 0 else ("🔴 LOSING" if pnl_pct < 0 else "⚪ EVEN")
                pnl_sign = "+" if pnl_pct >= 0 else ""

                stage = pos.get("is_scaled_out", 0) or 0
                ladder = settings.TP_LADDER

                # Built from TP_LADDER so the display can never drift from the engine.
                ladder_lines = ""
                banked_pct = 0.0
                for i, (trig, bank, lock) in enumerate(ladder, start=1):
                    tp_price = entry * (1 + trig / 100)
                    done = stage >= i
                    if done:
                        banked_pct += bank * 100
                    mark = "✅" if done else ("🚀" if i == len(ladder) else "🎯")
                    if i == len(ladder):
                        what = "closes the position"
                    else:
                        what = f"bank {bank * 100:.0f}% & stop to +{lock:.0f}%"
                    ladder_lines += (f"   {mark} <b>TP{i} (+{trig:.0f}%):</b> "
                                     f"${tp_price:.8f} ({what})\n")

                if stage <= 0:
                    stage_badge = (f"⏳ <b>Stage:</b> hunting TP1 "
                                   f"(+{ladder[0][0]:.0f}%)")
                else:
                    nxt = (f" | next TP{stage + 1} +{ladder[stage][0]:.0f}%"
                           if stage < len(ladder) else "")
                    stage_badge = (f"🎯 <b>Stage:</b> TP{stage} banked "
                                   f"({banked_pct:.0f}% sold){nxt}")

                # Once the stale rule is armed, say so — a position about to be closed for
                # drifting should not be a surprise.
                if (settings.TP_STALE_HOURS > 0 and stage >= settings.TP_STALE_AFTER_TIER):
                    stage_badge += (f"\n   ⏱ <b>Slot timer:</b> closes if idle "
                                    f"{settings.TP_STALE_HOURS:.0f}h after the last tier")

                tx_link = ""
                if pos.get("tx_hash"):
                    tx_link = f"\n   🔗 <b>Solscan:</b> <a href=\"https://solscan.io/tx/{pos['tx_hash']}\">View On-Chain Tx</a>"

                msg += (
                    f"🪙 <b>{pos['token_symbol']}</b> ({pos['chain'].upper()}) — {status_emoji}\n"
                    f"   <b>Live PnL:</b> <b>{pnl_sign}{pnl_pct:.2f}% ({pnl_sign}${pnl_usd:.2f})</b>\n"
                    f"   <b>Live Price:</b> ${cur_price:.8f}\n"
                    f"   <b>Entry Price:</b> ${entry:.8f} | Size: ${pos['position_size_usd']:.2f}\n"
                    f"   🛑 <b>Stop Loss:</b> ${pos['stop_loss_price']:.8f} ({sl_pct:+.1f}%)\n"
                    f"{ladder_lines}"
                    f"   {stage_badge}\n"
                    f"   👤 <b>Trader:</b> {trader_name}{tx_link}\n\n"
                )

            if not wallet_filter:
                msg += "💡 <i>Filter by account:</i> <code>/positions [name]</code> (e.g. <code>/positions kevin</code>)"

            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_leaderboard(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show top traders by trust score."""
        try:
            traders = await self.db.get_all_traders()
            scored_traders = [t for t in traders if t["trust_score"] > 0]

            if not scored_traders:
                await update.message.reply_text(
                    "No scored traders yet.\n\n"
                    "Traders need at least 5 tracked signals with price data to get a score."
                )
                return

            msg = "<b>Trader Leaderboard</b>\n========================\n\n"

            for i, trader in enumerate(scored_traders[:10], 1):
                name = trader["display_name"] or trader["username"] or "Unknown"
                win_rate = 0
                if trader["total_signals"] > 0:
                    win_rate = (trader["winning_signals"] / trader["total_signals"]) * 100

                copyable = "Copying" if trader["trust_score"] >= settings.MIN_TRUST_SCORE_TO_COPY else "Tracking"

                msg += (
                    f"#{i} <b>{name}</b>\n"
                    f"   Score: {trader['trust_score']:.1f} | "
                    f"Win: {win_rate:.0f}% | "
                    f"Avg: {trader['avg_return_pct']:+.1f}%\n"
                    f"   Signals: {trader['total_signals']} | {copyable}\n\n"
                )

            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    # ──────────────────────────────────────────────
    #  TEST COMMANDS — For testing the pipeline
    # ──────────────────────────────────────────────

    async def _cmd_test(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Force a paper trade on a token (bypasses trust score).
        Usage: /test <token_address>
        """
        if not context.args:
            await update.message.reply_text(
                "<b>Usage:</b> /test [token_address]\n\n"
                "<b>Examples:</b>\n"
                "/test So11111111111111111111111111111112\n"
                "/test 0xdac17f958d2ee523a2206206994597c13d831ec7\n\n"
                "This forces a paper trade (skips trust score check) so you can test the system.",
                parse_mode=ParseMode.HTML
            )
            return

        token_address = context.args[0].strip()
        await update.message.reply_text(f"Testing token: {token_address[:16]}...\nFetching price and safety data...")

        try:
            if not self.market_data:
                await update.message.reply_text("Error: Market data not initialized. Restart the bot.")
                return

            # Step 1: Detect chain
            chain = "ethereum" if token_address.startswith("0x") else "solana"

            # Step 2: Get price
            price_data = await self.market_data.get_token_price(token_address, chain)
            if not price_data or price_data.get("price_usd", 0) <= 0:
                await update.message.reply_text(
                    f"Could not find price for this token on {chain}.\n"
                    "Make sure the address is correct and the token has liquidity on a DEX."
                )
                return

            entry_price = price_data["price_usd"]
            symbol = price_data.get("symbol", "UNKNOWN")
            liquidity = price_data.get("liquidity_usd", 0)

            # Step 3: Safety check
            safety = await self.token_checker.check_token_safety(token_address, chain)

            safety_msg = (
                f"<b>Token Analysis: {symbol}</b>\n"
                f"========================\n\n"
                f"Chain: {chain}\n"
                f"Price: ${entry_price:.10f}\n"
                f"Liquidity: ${liquidity:,.0f}\n"
                f"24h Change: {price_data.get('price_change_24h', 0):.1f}%\n"
                f"Volume: ${price_data.get('volume_24h', 0):,.0f}\n"
                f"DEX: {price_data.get('dex', 'Unknown')}\n\n"
                f"<b>Safety Check:</b>\n"
                f"Safe: {'YES' if safety['is_safe'] else 'NO'}\n"
                f"Honeypot: {'YES - DANGER!' if safety['is_honeypot'] else 'No'}\n"
                f"Risk Level: {safety['risk_level']}\n"
            )

            if safety['reasons']:
                safety_msg += "Warnings: " + ", ".join(safety['reasons']) + "\n"

            await update.message.reply_text(safety_msg, parse_mode=ParseMode.HTML)


            # Step 4: Force paper trade (test mode — bypass trust score)
            portfolio = await self.db.get_portfolio()
            current_balance = portfolio["current_balance"] if portfolio else 100

            # Use risk manager for proper position sizing
            test_trust_score = 70  # Simulate a "good" trader for test
            position_size = self.risk_manager.calculate_position_size(test_trust_score, current_balance)
            sl_price = self.risk_manager.get_stop_loss_price(entry_price, test_trust_score)
            tp_price = self.risk_manager.get_take_profit_price(entry_price, test_trust_score)

            sl_pct = ((sl_price - entry_price) / entry_price) * 100
            tp_pct = ((tp_price - entry_price) / entry_price) * 100
            rr_ratio = abs(tp_pct / sl_pct) if sl_pct != 0 else 0
            max_loss = position_size * abs(sl_pct) / 100

            # Create a test trader
            test_trader = await self.db.get_or_create_trader(
                telegram_user_id=str(update.effective_user.id),
                username=update.effective_user.username or "tester",
                display_name="Test Trade",
                channel_id="test"
            )

            # Record signal
            signal_id = await self.db.add_signal(
                trader_id=test_trader["id"],
                message_id=update.message.message_id,
                channel_id="test",
                token_address=token_address,
                token_symbol=symbol,
                chain=chain,
                action="BUY",
                entry_price=entry_price,
                is_honeypot=safety["is_honeypot"],
                liquidity_usd=liquidity,
                raw_message=f"/test {token_address}"
            )

            # Open paper trade
            trade_id = await self.paper_trader.open_position(
                signal_id=signal_id,
                trader_id=test_trader["id"],
                token_address=token_address,
                token_symbol=symbol,
                chain=chain,
                entry_price=entry_price,
                position_size_usd=position_size,
                stop_loss_price=sl_price,
                take_profit_price=tp_price
            )

            # Check if trade was executed live
            open_trades = await self.db.get_open_trades()
            current_t = next((t for t in open_trades if t["id"] == trade_id), None)
            is_live_trade = bool(current_t and current_t.get("is_live"))
            tx_h = current_t.get("tx_hash") if current_t else None

            title = "⚡ <b>LIVE ON-CHAIN TRADE OPENED (Test)</b>" if is_live_trade else "📝 <b>PAPER TRADE OPENED (Test)</b>"
            solscan_line = f"\n🔗 <b>Solscan:</b> <a href=\"https://solscan.io/tx/{tx_h}\">View on Solscan</a>\n" if tx_h else ""

            trade_msg = (
                f"{title}\n"
                f"========================\n\n"
                f"Trade ID: #{trade_id}\n"
                f"Token: <b>{symbol}</b>\n"
                f"Chain: {chain}\n"
                f"Entry: ${entry_price:.10f}\n"
                f"Size: ${position_size:.2f}\n"
                f"{solscan_line}\n"
                f"<b>Risk Management:</b>\n"
                f"Stop Loss: ${sl_price:.10f} ({sl_pct:.1f}%)\n"
                f"Take Profit: ${tp_price:.10f} (+{tp_pct:.1f}%)\n"
                f"Risk/Reward: 1:{rr_ratio:.1f}\n"
                f"Max Loss: ${max_loss:.2f} ({settings.MAX_RISK_PER_TRADE_PCT}% of balance)\n"
                f"Trailing Stop: Activates at +{settings.TRAILING_STOP_ACTIVATION_PCT}%\n"
                f"Timeout: {settings.POSITION_TIMEOUT_HOURS}h\n\n"
                f"Bot checks SL/TP every 15s.\n"
                f"/positions - see live status\n"
                f"/portfolio - see your balance"
            )
            await update.message.reply_text(trade_msg, parse_mode=ParseMode.HTML, disable_web_page_preview=False)

        except Exception as e:
            logger.error("Test command error: %s", e, exc_info=True)
    async def _cmd_close(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Manually close an open position at current market price.
        Usage: /close [trade_id]
        """
        if not context.args:
            open_trades = await self.db.get_open_trades()
            if not open_trades:
                await update.message.reply_text("No open trades to close.")
                return
            msg = "<b>Open Positions:</b>\n\n"
            for t in open_trades:
                cur_p = t["entry_price"]
                try:
                    pinfo = await self.market_data.get_token_price(t["token_address"], t["chain"])
                    if pinfo and pinfo.get("price_usd", 0) > 0:
                        cur_p = pinfo["price_usd"]
                except Exception:
                    pass
                pnl_pct = ((cur_p - t["entry_price"]) / t["entry_price"] * 100) if t["entry_price"] > 0 else 0
                pnl_sign = "+" if pnl_pct >= 0 else ""
                live_tag = "⚡ LIVE" if t.get("is_live") else "📝 PAPER"
                msg += f"• <b>Trade #{t['id']}</b> ({live_tag}): <b>{t['token_symbol']}</b>\n"
                msg += f"  Size: ${t['position_size_usd']:.2f} | Entry: ${t['entry_price']:.6f}\n"
                msg += f"  Current: ${cur_p:.6f} ({pnl_sign}{pnl_pct:.1f}%)\n\n"
            msg += "To close a position, type: <code>/close [trade_id]</code>\nExample: <code>/close 1</code>"
            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
            return

        try:
            trade_id = int(context.args[0].replace("#", "").strip())
        except ValueError:
            await update.message.reply_text("Invalid trade ID. Example: /close 1")
            return

        await update.message.reply_text(f"⏳ Closing trade #{trade_id} at current market price...")
        try:
            closed = await self.paper_trader.manual_close(trade_id)
            if not closed:
                await update.message.reply_text(f"Trade #{trade_id} not found or already closed.")
                return

            pnl_sign = "+" if closed["pnl_usd"] >= 0 else ""
            solscan_line = ""
            all_trades = await self.db.get_all_trades(limit=10)
            target_t = next((t for t in all_trades if t["id"] == trade_id), None)
            exit_tx = target_t.get("exit_tx_hash") if target_t else None
            if exit_tx:
                solscan_line = f"\n🔗 <b>Solscan:</b> <a href=\"https://solscan.io/tx/{exit_tx}\">View Exit Tx</a>\n"

            msg = (
                f"✅ <b>Trade #{trade_id} Closed!</b>\n"
                f"========================\n\n"
                f"Token: <b>{closed['token_symbol']}</b>\n"
                f"Entry Price: ${closed['entry_price']:.10f}\n"
                f"Exit Price: ${closed['exit_price']:.10f}\n"
                f"Size: ${closed['position_size']:.2f}\n"
                f"PnL: <b>{pnl_sign}${closed['pnl_usd']:.2f} ({pnl_sign}{closed['pnl_pct']:.2f}%)</b>\n"
                f"{solscan_line}\n"
                f"/portfolio - see updated balance"
            )
            await update.message.reply_text(msg, parse_mode=ParseMode.HTML, disable_web_page_preview=False)
        except Exception as e:
            logger.error("Error closing trade #%s: %s", trade_id, e, exc_info=True)
            await update.message.reply_text(f"Error closing trade: {e}")

    async def _cmd_check(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Check token safety without trading.
        Usage: /check <token_address>
        """
        if not context.args:
            await update.message.reply_text("Usage: /check [token_address]")
            return

        token_address = context.args[0].strip()
        await update.message.reply_text(f"Checking {token_address[:16]}...")

        try:
            chain = "ethereum" if token_address.startswith("0x") else "solana"
            price_data = await self.market_data.get_token_price(token_address, chain)
            safety = await self.token_checker.check_token_safety(token_address, chain)

            if not price_data:
                await update.message.reply_text("Token not found on DexScreener.")
                return

            msg = (
                f"<b>Safety Report</b>\n"
                f"========================\n\n"
                f"Token: <b>{price_data.get('symbol', '???')}</b> ({price_data.get('name', '')})\n"
                f"Chain: {chain}\n"
                f"Price: ${price_data['price_usd']:.10f}\n"
                f"Liquidity: ${price_data.get('liquidity_usd', 0):,.0f}\n\n"
                f"Safe: {'YES' if safety['is_safe'] else 'NO'}\n"
                f"Honeypot: {'YES!' if safety['is_honeypot'] else 'No'}\n"
                f"Risk: {safety['risk_level']}\n"
                f"Liquidity OK: {'Yes' if safety['has_sufficient_liquidity'] else 'No (too low)'}\n"
            )
            if safety['reasons']:
                msg += "\nIssues:\n" + "\n".join(f"- {r}" for r in safety['reasons'])

            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_price(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Get current token price.
        Usage: /price <token_address>
        """
        if not context.args:
            await update.message.reply_text("Usage: /price [token_address]")
            return

        token_address = context.args[0].strip()

        try:
            chain = "ethereum" if token_address.startswith("0x") else "solana"
            price_data = await self.market_data.get_token_price(token_address, chain)

            if not price_data:
                await update.message.reply_text("Token not found.")
                return

            msg = (
                f"<b>{price_data.get('symbol', '???')}</b> ({price_data.get('name', '')})\n\n"
                f"Price: ${price_data['price_usd']:.10f}\n"
                f"24h Change: {price_data.get('price_change_24h', 0):+.1f}%\n"
                f"Volume 24h: ${price_data.get('volume_24h', 0):,.0f}\n"
                f"Liquidity: ${price_data.get('liquidity_usd', 0):,.0f}\n"
                f"DEX: {price_data.get('dex', 'Unknown')}\n"
                f"Chain: {chain}"
            )
            await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def notify_admin(self, html: str) -> bool:
        """
        Push a plain message to the operator. Used by the background keepers (gas,
        reconciliation) so operational problems reach a human instead of only the log,
        which on Render is ephemeral and rarely read.
        """
        if not self.app or not settings.TELEGRAM_ADMIN_CHAT_ID:
            return False
        try:
            await self.app.bot.send_message(
                chat_id=settings.TELEGRAM_ADMIN_CHAT_ID,
                text=html,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return True
        except Exception as e:
            logger.error("notify_admin failed: %s", e)
            return False

    async def send_trade_close_notification(self, closed_trade: dict) -> None:
        """Send notification when a trade is closed by SL/TP."""
        if not self.app or not settings.TELEGRAM_ADMIN_CHAT_ID:
            return

        pnl = closed_trade.get("pnl_usd", 0)
        status = closed_trade.get("status", "CLOSED")
        status_label = "TAKE PROFIT" if status == "CLOSED_TP" else "STOP LOSS"
        pnl_sign = "+" if pnl >= 0 else ""

        msg = (
            f"<b>TRADE CLOSED - {status_label}</b>\n\n"
            f"Token: <b>{closed_trade.get('token_symbol', '???')}</b>\n"
            f"Entry: ${closed_trade.get('entry_price', 0):.10f}\n"
            f"Exit: ${closed_trade.get('exit_price', 0):.10f}\n"
            f"Size: ${closed_trade.get('position_size', 0):.2f}\n"
            f"PnL: <b>{pnl_sign}${pnl:.2f} ({pnl_sign}{closed_trade.get('pnl_pct', 0):.1f}%)</b>\n"
            f"Trader: {closed_trade.get('trader_name', 'Unknown')}"
        )

        try:
            await self.app.bot.send_message(
                chat_id=settings.TELEGRAM_ADMIN_CHAT_ID,
                text=msg,
                parse_mode=ParseMode.HTML
            )
        except Exception as e:
            logger.error("Failed to send admin close notification: %s", e)

        # Broadcast to VIP Channel if configured
        if settings.VIP_CHANNEL_ID:
            token_sym = closed_trade.get('token_symbol', '???')
            pnl_pct = closed_trade.get('pnl_pct', 0)
            exit_p = closed_trade.get('exit_price', 0)
            entry_p = closed_trade.get('entry_price', 0)
            trader_name = closed_trade.get('trader_name', 'Elite Trader')

            if status in ("CLOSED_TP", "CLOSED_TRAIL"):
                vip_close_msg = (
                    "🎯 <b>TAKE PROFIT HIT! 🚀</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🪙 <b>Token:</b> <code>${token_sym}</code>\n"
                    f"📈 <b>Gain:</b> <b>{pnl_sign}{pnl_pct:.1f}%</b> ({pnl_sign}${pnl:.2f})\n"
                    f"🏁 <b>Exit Price:</b> ${exit_p:.8f}\n"
                    f"💰 <b>Entry Price:</b> ${entry_p:.8f}\n"
                    f"👤 <b>Elite Trader:</b> {trader_name}\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    "💎 <i>VIP members locked in profit!</i>"
                )
            else:
                vip_close_msg = (
                    "🛡️ <b>TRADE CLOSED (Risk Management)</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🪙 <b>Token:</b> <code>${token_sym}</code>\n"
                    f"📉 <b>Result:</b> {pnl_sign}{pnl_pct:.1f}%\n"
                    "🛡️ <i>Downside strictly contained by automated Stop Loss</i>"
                )

            try:
                await self.app.bot.send_message(
                    chat_id=settings.VIP_CHANNEL_ID,
                    text=vip_close_msg,
                    parse_mode=ParseMode.HTML
                )
            except Exception as e:
                logger.error("Failed to send VIP close notification: %s", e)

    # ──────────────────────────────────────────────
    #  Daily Progress & Performance Recap
    # ──────────────────────────────────────────────

    def format_daily_recap(self, stats: dict, hours: float = 24.0) -> str:
        """Format an aesthetic daily recap summary card for Telegram."""
        total_trades = stats["total_trades"]
        pnl_usd = stats["total_pnl_usd"]
        pnl_sign = "+" if pnl_usd >= 0 else ""
        balance = stats["current_balance"]
        volume = stats["total_volume_usd"]
        win_rate = stats["win_rate"]
        wins = stats["winning_trades"]
        losses = stats["losing_trades"]
        open_pos = stats["open_positions"]

        title_hours = f"Last {int(hours)} Hours" if hours != 24 else "Daily (Last 24 Hours)"

        msg = (
            "📊 <b>FOMO VIP DAILY PERFORMANCE RECAP</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📅 <b>Period:</b> {title_hours}\n"
            f"💰 <b>Portfolio Balance:</b> <b>${balance:,.2f}</b>\n"
            f"📈 <b>24h Realized Profit:</b> <b>{pnl_sign}${pnl_usd:,.2f}</b>\n"
            f"💵 <b>Capital Deployed:</b> ${volume:,.2f}\n\n"
            f"🎯 <b>Win Rate:</b> <b>{win_rate:.1f}%</b> ({wins} Wins / {losses} Losses)\n"
            f"🔢 <b>Total Completed Trades:</b> {total_trades}\n"
            f"⏳ <b>Active Open Positions:</b> {open_pos}\n"
        )

        if stats.get("best_trade"):
            best = stats["best_trade"]
            best_sign = "+" if (best.get("pnl_pct") or 0) >= 0 else ""
            msg += f"🚀 <b>Best Trade:</b> ${best.get('token_symbol', '???')} ({best_sign}{best.get('pnl_pct', 0):.1f}%)\n"

        if stats.get("worst_trade"):
            worst = stats["worst_trade"]
            worst_sign = "+" if (worst.get("pnl_pct") or 0) >= 0 else ""
            msg += f"🛡️ <b>Worst Trade:</b> ${worst.get('token_symbol', '???')} ({worst_sign}{worst.get('pnl_pct', 0):.1f}%)\n"

        if stats.get("top_trader"):
            top = stats["top_trader"]
            top_pnl_sign = "+" if top.get("pnl", 0) >= 0 else ""
            msg += f"🏆 <b>Top Elite Trader:</b> {top['name']} ({top['wins']}/{top['trades']} wins, {top_pnl_sign}${top['pnl']:.2f})\n"

        msg += (
            "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "🤖 <i>Automated Copy-Trading Powered by FOMO AI VIP Engine</i>\n"
            "💎 <i>Continuous 24/7 scanning for elite alpha</i>"
        )
        return msg

    async def send_daily_recap(self, hours: float = 24.0, target_chat_id: int | None = None) -> str:
        """
        Generate and broadcast the daily performance recap.
        If target_chat_id is given, sends only there. Otherwise broadcasts to Admin & VIP Channel.
        """
        if not self.app:
            return "Telegram app not initialized"

        stats = await self.db.get_daily_stats(hours=hours)
        recap_msg = self.format_daily_recap(stats, hours=hours)

        if target_chat_id:
            try:
                await self.app.bot.send_message(
                    chat_id=target_chat_id,
                    text=recap_msg,
                    parse_mode=ParseMode.HTML
                )
            except Exception as e:
                logger.error("Failed to send daily recap to %s: %s", target_chat_id, e)
            return recap_msg

        # Broadcast to Admin Chat
        if settings.TELEGRAM_ADMIN_CHAT_ID:
            try:
                await self.app.bot.send_message(
                    chat_id=settings.TELEGRAM_ADMIN_CHAT_ID,
                    text=recap_msg,
                    parse_mode=ParseMode.HTML
                )
            except Exception as e:
                logger.error("Failed to send daily recap to admin: %s", e)

        # Broadcast to VIP Channel
        if settings.VIP_CHANNEL_ID:
            try:
                await self.app.bot.send_message(
                    chat_id=settings.VIP_CHANNEL_ID,
                    text=recap_msg,
                    parse_mode=ParseMode.HTML
                )
            except Exception as e:
                logger.error("Failed to send daily recap to VIP channel: %s", e)

        return recap_msg

    async def _cmd_recap(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Show daily performance report.
        Usage:
          /recap - View last 24h recap
          /recap 12 - View last 12h recap
          /recap channel - Force broadcast recap to the VIP Channel right now
        """
        args = context.args
        hours = 24.0
        broadcast_channel = False

        if args:
            arg0 = args[0].lower()
            if arg0 in ("channel", "vip", "broadcast"):
                broadcast_channel = True
            else:
                try:
                    hours = float(arg0)
                except ValueError:
                    hours = 24.0

        if broadcast_channel:
            await self.send_daily_recap(hours=hours, target_chat_id=None)
            await update.message.reply_text("✅ <b>Daily Recap broadcasted to VIP Channel and Admin!</b>", parse_mode=ParseMode.HTML)
        else:
            stats = await self.db.get_daily_stats(hours=hours)
            recap_msg = self.format_daily_recap(stats, hours=hours)
            await update.message.reply_text(recap_msg, parse_mode=ParseMode.HTML)

    # ──────────────────────────────────────────────
    #  Multi-Account / Managed Wallets Commands
    # ──────────────────────────────────────────────

    async def _cmd_wallets(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """List all connected managed wallets (for friend / VIP client accounts)."""
        wallets = await self.db.get_managed_wallets()
        if not wallets:
            await update.message.reply_text(
                "<b>No Secondary Wallets Configured</b>\n\n"
                "To add a wallet for your friend or VIP client, use:\n"
                "<code>/addwallet [name] [chain] [address] [capital_usd]</code>\n\n"
                "Example:\n"
                "<code>/addwallet Friend_Alex solana 7xKX... 50</code>",
                parse_mode=ParseMode.HTML
            )
            return

        msg = "<b>Connected Trading Wallets</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"
        for w in wallets:
            status = "🟢 ACTIVE" if w.get("is_active") else "🔴 PAUSED"
            mode = (w.get("trading_mode") or "PAPER").upper()
            mode_badge = "⚡ LIVE" if mode == "LIVE" else "📝 PAPER"
            addr = w["address"]
            short_addr = f"{addr[:6]}...{addr[-4:]}" if len(addr) > 12 else addr

            bal_str = ""
            if w["chain"].lower() == "solana" and hasattr(self, "solana_trader") and self.solana_trader:
                try:
                    sol_bal = await self.solana_trader.get_sol_balance(addr)
                    usdc_bal = await self.solana_trader.get_usdc_balance(addr) or 0.0  # display only
                    bal_str = f"\nOn-Chain: <b>{sol_bal:.4f} SOL</b> | <b>${usdc_bal:.2f} USDC</b>"
                except Exception:
                    pass

            msg += (
                f"👤 <b>{w['owner_name']}</b> ({w['chain'].upper()})\n"
                f"Mode: <b>{mode_badge}</b> | Status: {status}\n"
                f"Address: <code>{short_addr}</code>{bal_str}\n"
                f"Allocated Capital: ${w['allocated_capital']:.2f}\n"
                f"ID: #{w['id']}\n\n"
            )
        msg += "💡 <i>Switch mode anytime:</i> <code>/setmode [id] [paper/live]</code>"
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)

    async def _cmd_addwallet(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Add a wallet for a friend or VIP subscriber."""
        args = context.args
        if len(args) < 3:
            await update.message.reply_text(
                "Usage: <code>/addwallet [name] [chain] [address] [optional_capital] [optional_mode]</code>\n\n"
                "Example (Paper mode trial):\n<code>/addwallet Alex solana 7xKX... 50 paper</code>\n\n"
                "Example (Live mode):\n<code>/addwallet Alex solana 7xKX... 100 live</code>",
                parse_mode=ParseMode.HTML
            )
            return

        name = args[0]
        chain = args[1].lower()
        address = args[2]
        try:
            capital = float(args[3]) if len(args) > 3 else 50.0
        except ValueError:
            capital = 50.0

        mode = "PAPER"
        if len(args) > 4 and args[4].upper() in ("LIVE", "PAPER"):
            mode = args[4].upper()

        wallet_id = await self.db.add_managed_wallet(
            owner_name=name,
            chain=chain,
            address=address,
            allocated_capital=capital
        )
        if mode == "LIVE":
            await self.db.set_wallet_mode(wallet_id, "LIVE")

        mode_badge = "⚡ LIVE (Real SOL)" if mode == "LIVE" else "📝 PAPER (Simulation)"
        await update.message.reply_text(
            f"✅ <b>Wallet #{wallet_id} Added Successfully!</b>\n\n"
            f"Owner: <b>{name}</b>\n"
            f"Chain: {chain.upper()}\n"
            f"Mode: <b>{mode_badge}</b>\n"
            f"Address: <code>{address}</code>\n"
            f"Allocated Capital: ${capital:.2f}\n\n"
            f"💡 <i>Switch between Paper/Live anytime with:</i>\n"
            f"<code>/setmode {wallet_id} {'paper' if mode == 'LIVE' else 'live'}</code>",
            parse_mode=ParseMode.HTML
        )

    async def _cmd_setmode(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Switch a managed wallet between PAPER and LIVE trading mode."""
        args = context.args
        if len(args) < 2:
            await update.message.reply_text(
                "Usage: <code>/setmode [wallet_id] [paper/live]</code>\n\n"
                "Example:\n<code>/setmode 1 live</code>\n<code>/setmode 1 paper</code>",
                parse_mode=ParseMode.HTML
            )
            return

        try:
            wallet_id = int(args[0])
            new_mode = args[1].upper()
            if new_mode not in ("PAPER", "LIVE"):
                await update.message.reply_text("Invalid mode. Choose either <code>paper</code> or <code>live</code>.")
                return

            wallet = await self.db.get_wallet_by_id(wallet_id)
            if not wallet:
                await update.message.reply_text(f"Wallet #{wallet_id} not found. Use /wallets to check IDs.")
                return

            success = await self.db.set_wallet_mode(wallet_id, new_mode)
            if success:
                badge = "⚡ LIVE TRADING (Real Funds)" if new_mode == "LIVE" else "📝 PAPER TRADING (Simulated)"
                await update.message.reply_text(
                    f"✅ <b>Wallet #{wallet_id} ({wallet['owner_name']}) Updated!</b>\n\n"
                    f"New Mode: <b>{badge}</b>",
                    parse_mode=ParseMode.HTML
                )
            else:
                await update.message.reply_text("Failed to update wallet mode.")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_withdraw(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Admin-only on-chain SOL withdrawal command.
        Withdraws profits directly from Kevin's wallet (or any managed wallet) to an external address.
        """
        user_id = update.effective_user.id if update.effective_user else 0
        if settings.TELEGRAM_ADMIN_CHAT_ID and user_id != settings.TELEGRAM_ADMIN_CHAT_ID:
            await update.message.reply_text("⛔ <b>Unauthorized:</b> Only the bot admin can withdraw funds.", parse_mode=ParseMode.HTML)
            return

        if not hasattr(self, "solana_trader") or not self.solana_trader:
            await update.message.reply_text("❌ Solana live execution engine is not active.")
            return

        args = context.args
        if not args:
            await update.message.reply_text(
                "💸 <b>On-Chain SOL Withdrawal</b>\n━━━━━━━━━━━━━━━━━━━━━\n"
                "Withdraw your profits from live trading directly to any Solana wallet.\n\n"
                "<b>Usage:</b>\n"
                "<code>/withdraw [destination_address] [amount_sol]</code>\n"
                "<code>/withdraw [destination_address] all</code>\n"
                "<code>/withdraw [account_name] [destination_address] [amount_sol]</code>\n\n"
                "<b>Examples:</b>\n"
                "<code>/withdraw 2cDhzgXZBv8MJckeWeJXoxTswp7xncnQg6LdVJteKGFz 0.5</code>\n"
                "<code>/withdraw kevin 2cDhzgXZBv8MJckeWeJXoxTswp7xncnQg6LdVJteKGFz all</code>",
                parse_mode=ParseMode.HTML
            )
            return

        # Parse account if first arg matches a wallet name or ID
        target_priv_key = settings.SOLANA_PRIVATE_KEY
        target_name = "Kevin"
        dest_addr = ""
        amount_sol = 0.0

        if len(args) >= 2:
            # Check if arg0 is an account name
            wallet = await self.db.get_wallet_by_name(args[0])
            if wallet:
                target_name = wallet["owner_name"]
                target_priv_key = wallet.get("private_key") or settings.SOLANA_PRIVATE_KEY
                dest_addr = args[1]
                amt_str = args[2] if len(args) > 2 else "all"
            else:
                dest_addr = args[0]
                amt_str = args[1]
        else:
            dest_addr = args[0]
            amt_str = "all"

        if not target_priv_key:
            await update.message.reply_text("❌ No private key available for this account.")
            return

        if amt_str.lower() in ("all", "max"):
            amount_sol = 0.0  # transfer_sol will auto-send all available minus gas reserve
        else:
            try:
                amount_sol = float(amt_str)
                if amount_sol <= 0:
                    await update.message.reply_text("Amount must be greater than 0 SOL.")
                    return
            except ValueError:
                await update.message.reply_text("Invalid amount. Use a number like <code>0.25</code> or <code>all</code>.")
                return

        status_msg = await update.message.reply_text("⏳ Processing on-chain withdrawal via Solana RPC...")

        try:
            res = await self.solana_trader.transfer_sol(
                private_key_b58=target_priv_key,
                destination_address=dest_addr,
                sol_amount=amount_sol
            )

            if res.get("success"):
                sent = res.get("amount_sol", 0)
                rem = res.get("remaining_balance", 0)
                solscan_url = res.get("solscan_url")
                sig = res.get("signature")

                await status_msg.edit_text(
                    f"✅ <b>WITHDRAWAL SUCCESSFUL!</b> 🚀\n━━━━━━━━━━━━━━━━━━━━━\n\n"
                    f"👤 <b>Account:</b> {target_name}\n"
                    f"💸 <b>Sent:</b> <b>{sent:.4f} SOL (~${sent * (await self._sol_price()):.2f})</b>\n"
                    f"📥 <b>To Address:</b> <code>{dest_addr}</code>\n"
                    f"💼 <b>Remaining Balance:</b> {rem:.4f} SOL\n\n"
                    f"🔗 <b>Solscan:</b> <a href=\"{solscan_url}\">View on Solscan</a>\n"
                    f"🔑 <b>Tx Hash:</b> <code>{sig[:16]}...</code>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=False
                )
            else:
                await status_msg.edit_text(
                    f"❌ <b>Withdrawal Failed:</b>\n\n{res.get('error')}",
                    parse_mode=ParseMode.HTML
                )
        except Exception as e:
            await status_msg.edit_text(f"❌ Error executing withdrawal: {e}")


    # ══════════════════════════════════════════════════════════════════
    #  Operator controls (v3)
    #
    #  The bot previously had NO way to stop itself: no /halt, /pause or /panic, and
    #  MAX_DAILY_LOSS_PCT was never enforced anywhere. The human's only window into the
    #  system could not actually stop it. These commands close that gap.
    # ══════════════════════════════════════════════════════════════════

    async def _cmd_halt(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Stop opening new positions immediately. Existing positions are still managed."""
        reason = " ".join(context.args) if context.args else "halted manually by operator"
        await self.db.set_halted(True, reason)
        await update.message.reply_text(
            "🛑 <b>TRADING HALTED</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"<b>Reason:</b> {reason}\n\n"
            "• No new positions will be opened\n"
            "• Open positions ARE still monitored and will still hit SL/TP\n"
            "• This survives restarts\n\n"
            "Use <code>/resume</code> to start trading again.",
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Resume opening new positions."""
        was = await self.db.is_halted()
        prev = await self.db.get_state("halt_reason", "")
        await self.db.set_halted(False, "resumed by operator")
        await update.message.reply_text(
            "▶️ <b>TRADING RESUMED</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"
            + (f"Previously halted because: {prev}\n\n" if was and prev else "")
            + "The auto-trader will consider new positions on its next scan.",
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_risk(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show every live risk limit and how close we are to each."""
        if not self.risk_manager:
            await update.message.reply_text("Risk manager not available.")
            return
        s = await self.risk_manager.risk_snapshot()

        def bar(used, limit):
            if limit <= 0:
                return "n/a"
            pct = max(0.0, min(1.0, used / limit))
            filled = int(pct * 10)
            return ("#" * filled) + ("." * (10 - filled)) + f" {pct * 100:.0f}%"

        halt_line = (f"🛑 <b>HALTED</b> — {s['halt_reason']}\n\n" if s["halted"]
                     else "✅ <b>Active</b>\n\n")

        await update.message.reply_text(
            "🛡 <b>RISK STATUS</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"
            + halt_line
            + f"<b>Equity:</b> ${s['equity']:,.2f}  "
              f"(free ${s['balance']:,.2f} + deployed ${s['allocated']:,.2f})\n\n"
            + f"<b>Positions:</b> {s['open_positions']}/{s['max_positions']}\n"
              f"  <code>{bar(s['open_positions'], s['max_positions'])}</code>\n\n"
            + f"<b>Exposure:</b> {s['exposure_pct']:.1f}% / {s['max_exposure_pct']:.0f}%\n"
              f"  <code>{bar(s['exposure_pct'], s['max_exposure_pct'])}</code>\n\n"
            + f"<b>Daily PnL:</b> ${s['daily_pnl']:+,.2f}  "
              f"(auto-halt at -${s['daily_loss_limit']:,.2f})\n"
              f"  <code>{bar(abs(min(0, s['daily_pnl'])), s['daily_loss_limit'])}</code>\n\n"
            + f"<b>Drawdown:</b> {s['drawdown_pct']:.1f}% / {s['max_drawdown_pct']:.0f}%\n"
              f"  <code>{bar(s['drawdown_pct'], s['max_drawdown_pct'])}</code>\n\n"
            + f"<b>Consecutive losses:</b> {s['consecutive_losses']}/{s['max_consecutive_losses']}\n\n"
            + f"<b>Max per position:</b> ${s['max_position_usd']:,.2f} <i>(hard dollar cap)</i>",
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_reconcile(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Force the book to match the chain."""
        msg = await update.message.reply_text("🔄 Reconciling book against on-chain state...")
        try:
            rep = await self.paper_trader.reconcile(fix_balance=True)
        except Exception as e:
            await msg.edit_text(f"❌ Reconcile failed: {e}")
            return

        lines = [
            "🔄 <b>RECONCILIATION COMPLETE</b>\n━━━━━━━━━━━━━━━━━━━━━\n",
            f"<b>Positions checked:</b> {rep['checked']}",
            f"<b>Phantom positions closed:</b> {rep['phantom_closed']}",
            f"<b>Orphan holdings found:</b> {rep['orphans']}",
        ]
        if rep.get("balance_adjusted"):
            b = rep["balance_adjusted"]
            lines.append(f"<b>Book balance corrected:</b> ${b['from']:,.2f} -> ${b['to']:,.2f}")
        if rep.get("notes"):
            lines.append("\n<b>Details:</b>")
            lines += [f"• {n}" for n in rep["notes"][:12]]
        if rep.get("errors"):
            lines.append("\n<b>Errors:</b>")
            lines += [f"• {e}" for e in rep["errors"][:6]]
        if not rep["checked"] and not rep.get("notes"):
            lines.append("\nNothing to reconcile — book and chain agree.")

        await msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)

    async def _cmd_reclaim(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        Close empty token accounts and recover their locked SOL rent.

        Highest-ROI maintenance action available: the wallet had 34 dead accounts holding
        ~0.0517 SOL, about 26x its entire spendable SOL balance — the difference between
        "cannot open any new position" and "trades normally".
        """
        if not self.solana_trader or not settings.SOLANA_PRIVATE_KEY:
            await update.message.reply_text("Live wallet not configured.")
            return

        msg = await update.message.reply_text("♻️ Scanning for empty token accounts...")
        try:
            empties = await self.solana_trader.list_empty_token_accounts(settings.SOLANA_WALLET_ADDRESS)
            lam = sum(e["lamports"] for e in empties)
            px = await self._sol_price()
            if not empties:
                await msg.edit_text("♻️ No empty token accounts to reclaim.")
                return

            await msg.edit_text(
                f"♻️ Found <b>{len(empties)}</b> empty accounts holding "
                f"<b>{lam / 1e9:.6f} SOL</b> (~${lam / 1e9 * px:.2f}).\n\nClosing them...",
                parse_mode=ParseMode.HTML,
            )
            res = await self.solana_trader.close_empty_token_accounts(settings.SOLANA_PRIVATE_KEY)

            if res.get("success"):
                tx_lines = "\n".join(
                    f"🔗 <a href=\"https://solscan.io/tx/{s}\">tx {s[:10]}...</a>"
                    for s in res.get("signatures", [])[:4]
                )
                err_line = ("\n\n⚠️ " + "; ".join(res["errors"][:3])) if res.get("errors") else ""
                await msg.edit_text(
                    "♻️ <b>RENT RECLAIMED</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"
                    f"<b>Accounts closed:</b> {res['closed']}/{res['found']}\n"
                    f"<b>SOL recovered:</b> {res['reclaimed_sol']:.6f} "
                    f"(~${res['reclaimed_sol'] * px:.2f})\n"
                    f"<b>New SOL balance:</b> {res.get('sol_balance') or 0:.6f}\n\n"
                    + tx_lines + err_line,
                    parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                )
            else:
                await msg.edit_text(
                    "❌ Could not reclaim rent:\n" + "; ".join(res.get("errors", ["unknown"]))
                )
        except Exception as e:
            await msg.edit_text(f"❌ Reclaim failed: {e}")

    async def _cmd_gas(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Show gas health, or top up with `/gas topup`."""
        if not self.solana_trader:
            await update.message.reply_text("Live wallet not configured.")
            return
        addr = settings.SOLANA_WALLET_ADDRESS
        px = await self._sol_price()

        if context.args and context.args[0].lower() in ("topup", "top-up", "fill"):
            msg = await update.message.reply_text("⛽ Topping up gas (USDC -> SOL)...")
            res = await self.solana_trader.ensure_gas(settings.SOLANA_PRIVATE_KEY)
            if res.get("skipped"):
                await msg.edit_text(
                    f"⛽ No top-up needed — SOL balance {res.get('sol_balance') or 0:.6f} "
                    f"is above the floor ({settings.GAS_FLOOR_SOL})."
                )
            elif res.get("success"):
                await msg.edit_text(
                    "⛽ <b>Gas topped up.</b>\nSOL balance now "
                    f"<b>{res.get('sol_balance') or 0:.6f}</b>\n"
                    f"🔗 <a href=\"{res.get('solscan_url', '')}\">view tx</a>",
                    parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                )
            else:
                await msg.edit_text(f"❌ Gas top-up failed:\n{res.get('error')}")
            return

        sol = await self.solana_trader.get_sol_balance(addr)
        usdc = await self.solana_trader.get_usdc_balance(addr)
        probe = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
        gas = await self.solana_trader.gas_requirement_lamports(addr, probe)
        empties = await self.solana_trader.list_empty_token_accounts(addr)
        reclaimable = sum(e["lamports"] for e in empties) / 1e9

        ok = "✅" if gas.get("ok") else "❌"
        warn = (f"\n⚠️ {gas.get('reason')}\n" if not gas.get("ok") else "")
        sol_line = (f"<b>SOL:</b> {sol:.6f} (~${sol * px:.2f})" if sol is not None
                    else "<b>SOL:</b> <i>unavailable (RPC failed)</i>")
        usdc_line = (f"<b>USDC:</b> ${usdc:,.2f}" if usdc is not None
                     else "<b>USDC:</b> <i>unavailable (RPC failed)</i>")
        # An unreadable balance is reported as unreadable. Rendering it as "$0.00"
        # is how a throttled RPC gets mistaken for an empty wallet.
        parts = [
            "\u26fd <b>GAS STATUS</b>",
            "\u2501" * 21,
            "",
            sol_line,
            usdc_line,
            "",
            f"<b>Spendable SOL:</b> {gas.get('spendable_lamports', 0) / 1e9:.6f}",
            f"  <i>(on-chain minus the {gas.get('system_floor', 0) / 1e9:.6f} "
              f"non-spendable rent floor)</i>",
            f"<b>Needed for a new-token buy:</b> {gas.get('required_lamports', 0) / 1e9:.6f}",
            f"  <i>(incl. {gas.get('ata_rent', 0) / 1e9:.6f} token-account rent)</i>",
            "",
            f"{ok} <b>Can open new positions:</b> {'yes' if gas.get('ok') else 'NO'}",
        ]
        if warn:
            parts.append(warn.strip())
        parts += [
            "",
            f"<b>Floor / target:</b> {settings.GAS_FLOOR_SOL} / {settings.GAS_TARGET_SOL} SOL",
            f"<b>Reclaimable rent:</b> {reclaimable:.6f} SOL (~${reclaimable * px:.2f}) "
              f"in {len(empties)} closable accounts",
            "",
            "<code>/gas topup</code> to convert USDC into SOL now",
            "<code>/reclaim</code> to recover the rent above",
        ]
        await update.message.reply_text(
            "\n".join(parts),
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_truth(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        The honest scoreboard: realized PnL measured from actual on-chain settlement
        rather than from target prices.

        The old reporting computed stop-loss PnL at the stop PRICE rather than the fill,
        which is why every historical stop showed exactly -10.00% and every take-profit
        exactly +35.00%. That is what produced a reported +13.2% against a real -$8.87.
        """
        perf = await self.db.get_realized_performance()
        port = await self.db.get_portfolio()
        px = await self._sol_price()
        fee_usd = (perf.get("fees_sol") or 0) * px

        lines = [
            "📐 <b>HONEST PERFORMANCE</b>\n━━━━━━━━━━━━━━━━━━━━━\n",
            f"<b>Closed trades:</b> {perf['closed']}  "
            f"(<b>{perf['live_trades']}</b> on chain, "
            f"{perf['closed'] - perf['live_trades']} paper)",
            f"<b>Win rate:</b> {perf['win_rate']:.1f}%  ({perf['wins']} winners)",
            f"<b>Open positions:</b> {perf['open_trades']}",
            "",
            "<b>-- Measured on chain --</b>",
            f"USDC spent on entries:  ${perf['live_spent']:,.4f}",
            f"USDC returned on exits: ${perf['live_received']:,.4f}",
            f"<b>Net realized:</b> <b>${perf['live_realized_usd']:+,.4f}</b>",
            f"Network fees paid: {perf['fees_sol']:.6f} SOL (~${fee_usd:,.2f})",
            f"<b>After fees:</b> <b>${perf['live_realized_usd'] - fee_usd:+,.4f}</b>",
            "",
            "<b>-- Book --</b>",
            f"Balance: ${port['current_balance']:,.2f} (started ${port['initial_balance']:,.2f})",
            f"Recorded PnL: ${port['total_pnl_usd']:+,.2f}",
        ]
        if perf["needs_reconcile"]:
            lines += ["", f"⚠️ <b>{perf['needs_reconcile']} position(s) need reconciliation.</b> "
                          "Run <code>/reconcile</code>."]
        if perf["live_trades"] == 0:
            lines += ["", "<i>No on-chain trades settled yet — once they appear, the "
                          "chain-measured figures above are the ones to trust.</i>"]

        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    async def _cmd_ledger(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Append-only money trail: every credit and debit to the book."""
        try:
            n = int(context.args[0]) if context.args else 15
        except (ValueError, IndexError):
            n = 15
        rows = await self.db.get_ledger(min(max(n, 1), 40))
        if not rows:
            await update.message.reply_text("Ledger is empty.")
            return
        out = ["🧾 <b>LEDGER</b> (newest first)\n━━━━━━━━━━━━━━━━━━━━━\n"]
        for r in rows:
            bal = f"${r['balance_after']:,.2f}" if r["balance_after"] is not None else "-"
            detail = (f"\n   <i>{(r['detail'] or '')[:72]}</i>" if r.get("detail") else "")
            out.append(
                f"<code>{str(r['created_at'])[5:16]}</code> <b>{r['event']}</b> "
                f"{r['delta_usd']:+,.2f} -> {bal}" + detail
            )
        await update.message.reply_text("\n".join(out), parse_mode=ParseMode.HTML)
