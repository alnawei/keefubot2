"""Stateless Bot3 business plugin (synced from real bot3.py)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from telegram.ext import CallbackQueryHandler

from kf_bots.bots.base import BaseBotPlugin
from kf_bots.bots.bot3.content import (
    BOT3_BUY_PERSONAL_BUTTON_TEXT,
    BOT3_BUY_PERSONAL_URL,
    BOT3_CALLBACK_PATTERN,
    BOT3_CALLBACK_REPLIES,
    BOT3_MAIN_SITE_URL,
    BOT3_PLAIN_MENU_REPLIES,
    BOT3_PROXY_HUB_HTML,
    BOT3_START_KEYBOARD_LAYOUT,
    BOT3_WEBSITE_HTML,
)

if TYPE_CHECKING:
    from kf_bots.core.runtime import BotRuntime


class Bot3Plugin(BaseBotPlugin):
    """Independent Bot3 business behavior matching real bot3.py."""

    plugin_name = "bot3"

    def build_start_keyboard(self, runtime: "BotRuntime") -> ReplyKeyboardMarkup:
        keyboard = [
            [KeyboardButton(label) for label in row]
            for row in BOT3_START_KEYBOARD_LAYOUT
        ]
        return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)

    async def handle_private_text(
        self,
        update: Any,
        context: Any,
        runtime: "BotRuntime",
    ) -> bool:
        text = (update.message.text or "").strip()

        if text == "🌐 官网地址":
            inline_kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔗 点击进入官网主站", url=BOT3_MAIN_SITE_URL)],
                    [
                        InlineKeyboardButton("❓ 网站打不开？", callback_data="site_help"),
                        InlineKeyboardButton("📦 如何查询订单", callback_data="order_help"),
                    ],
                ]
            )
            await update.message.reply_html(
                BOT3_WEBSITE_HTML,
                reply_markup=inline_kb,
                disable_web_page_preview=True,
            )
            return True

        if text == "✈️ Telegram专用代理":
            inline_kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("👤 代理个人版", callback_data="proxy_personal"),
                        InlineKeyboardButton("👥 代理团队版", callback_data="proxy_team"),
                    ]
                ]
            )
            await update.message.reply_html(
                BOT3_PROXY_HUB_HTML,
                reply_markup=inline_kb,
            )
            return True

        reply_html = BOT3_PLAIN_MENU_REPLIES.get(text)
        if reply_html is None:
            return False

        await update.message.reply_html(reply_html)
        return True

    async def handle_inline_callback(self, update: Any, context: Any) -> None:
        """Handle Bot3's 4 business inline buttons (strictly separate from core ^vcode_)."""
        query = update.callback_query
        await query.answer()

        data = query.data or ""
        reply_html = BOT3_CALLBACK_REPLIES.get(data)
        if reply_html is None:
            return

        if data in ("site_help", "proxy_personal"):
            inline_kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            BOT3_BUY_PERSONAL_BUTTON_TEXT,
                            url=BOT3_BUY_PERSONAL_URL,
                        )
                    ]
                ]
            )
            await query.message.reply_html(
                reply_html,
                reply_markup=inline_kb,
                disable_web_page_preview=True,
            )
            return

        await query.message.reply_html(reply_html)

    def register_custom_handlers(self, application: Any, runtime: "BotRuntime") -> None:
        application.add_handler(
            CallbackQueryHandler(
                self.handle_inline_callback,
                pattern=BOT3_CALLBACK_PATTERN,
            )
        )
