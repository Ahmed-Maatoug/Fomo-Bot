"""
FOMO Copy Trading Bot — Signal Listener (Bot API version)
Monitors Telegram channels/groups using the Bot API instead of Telethon.
Just add your bot as an admin to the channels you want to monitor.
"""

import logging

from telegram import Update
from telegram.ext import MessageHandler, filters, ContextTypes

from core.copy_engine import CopyEngine
from config import settings

logger = logging.getLogger(__name__)


class SignalListener:
    """
    Listens for messages in channels/groups where the bot is added as admin.
    No Telethon or API ID/Hash needed — just add the bot to channels.
    """

    def __init__(self, copy_engine: CopyEngine, on_event_callback=None):
        self.copy_engine = copy_engine
        self.on_event_callback = on_event_callback
        self._app = None  # Will be set by main.py

    def get_handler(self):
        """Returns a MessageHandler that processes all text messages from groups/channels."""
        return MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            self._handle_message
        )

    async def _handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle incoming messages from monitored channels/groups."""
        try:
            message = update.effective_message
            chat = update.effective_chat

            if not message or not message.text:
                return

            # Only process messages from groups and channels
            if chat.type not in ["group", "supergroup", "channel"]:
                # Also allow private messages for testing
                if chat.type == "private" and chat.id != settings.TELEGRAM_ADMIN_CHAT_ID:
                    return

            # Get sender info
            sender = update.effective_user
            if sender:
                sender_id = str(sender.id)
                sender_username = sender.username or ""
                sender_name = f"{sender.first_name or ''} {sender.last_name or ''}".strip()
            else:
                # Channel post (no individual sender)
                sender_id = str(chat.id)
                sender_username = chat.username or ""
                sender_name = chat.title or str(chat.id)

            if not sender_name:
                sender_name = sender_username or sender_id

            channel_id = str(chat.id)

            logger.debug("Message from %s in %s (%s): %s",
                         sender_name, chat.title or "DM", channel_id, message.text[:100])

            # Process through copy engine
            result = await self.copy_engine.process_message(
                message_text=message.text,
                sender_id=sender_id,
                sender_username=sender_username,
                sender_name=sender_name,
                channel_id=channel_id,
                message_id=message.message_id
            )

            # Send notification callback if something noteworthy happened
            if self.on_event_callback and result["action"] != "NO_SIGNAL":
                try:
                    await self.on_event_callback(result)
                except Exception as cb_err:
                    logger.error("Event callback error: %s", cb_err)

        except Exception as e:
            logger.error("Error handling message: %s", e, exc_info=True)
