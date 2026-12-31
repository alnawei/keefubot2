"""Stateless Bot1 business plugin (synced from real bot1.py)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from kf_bots.bots.base import BaseBotPlugin
from kf_bots.bots.bot1.content import (
    BOT1_MENU_REPLIES,
    BOT1_PERSONAL_BUY_BUTTON_TEXT,
    BOT1_PERSONAL_BUY_URL,
    BOT1_PERSONAL_PROXY_HTML,
    BOT1_START_KEYBOARD_LAYOUT,
)

if TYPE_CHECKING:
    from kf_bots.core.runtime import BotRuntime


class Bot1Plugin(BaseBotPlugin):
    """Independent Bot1 business behavior matching real bot1.py."""

    plugin_name = "bot1"

    def build_start_keyboard(self, runtime: "BotRuntime") -> ReplyKeyboardMarkup:
        keyboard = [
            [KeyboardButton(label) for label in row]
            for row in BOT1_START_KEYBOARD_LAYOUT
        ]
        return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)

    async def handle_private_text(
        self,
        update: Any,
        context: Any,
        runtime: "BotRuntime",
    ) -> bool:
        text = (update.message.text or "").strip()

        if text == "✈️ 代理个人版":
            inline_kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            BOT1_PERSONAL_BUY_BUTTON_TEXT,
                            url=BOT1_PERSONAL_BUY_URL,
                        )
                    ]
                ]
            )
            await update.message.reply_html(
                BOT1_PERSONAL_PROXY_HTML,
                reply_markup=inline_kb,
                disable_web_page_preview=True,
            )
            return True

        reply_html = BOT1_MENU_REPLIES.get(text)
        if reply_html is None:
            return False
        await update.message.reply_html(reply_html)
        return True
