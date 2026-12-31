"""Forum topic lifecycle and customer contact card service."""

from __future__ import annotations

import logging
import random
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.helpers import mention_html

from kf_bots.core.runtime import BotRuntime

log = logging.getLogger(__name__)


class ForumService:
    """Manages admin-group forum topics, contact cards, and open/close state."""

    def __init__(self, runtime: BotRuntime):
        self.runtime = runtime

    async def send_contact_card(
        self,
        *,
        chat_id: int,
        message_thread_id: int,
        user: Any,
        context: Any,
    ) -> None:
        buttons = [
            [
                InlineKeyboardButton(
                    "🏆 高级会员" if getattr(user, "is_premium", False) else "✈️ 普通会员",
                    url="https://github.com/",
                )
            ]
        ]
        if getattr(user, "username", None):
            buttons.append(
                [InlineKeyboardButton("👤 直接联络", url=f"https://t.me/{user.username}")]
            )

        user_photo = await context.bot.get_user_profile_photos(user.id)
        if user_photo.total_count:
            pic = user_photo.photos[0][-1].file_id
            await context.bot.send_photo(
                chat_id,
                photo=pic,
                caption=(
                    f"👤 {mention_html(user.id, user.first_name)}\n\n"
                    f"📱 {user.id}\n\n"
                    f"🔗 @{user.username if user.username else '无'}"
                ),
                message_thread_id=message_thread_id,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML",
            )
        else:
            await context.bot.send_contact(
                chat_id,
                phone_number="11111",
                first_name=user.first_name,
                last_name=getattr(user, "last_name", None),
                message_thread_id=message_thread_id,
                reply_markup=InlineKeyboardMarkup(buttons),
            )

    async def ensure_user_topic(self, *, user: Any, context: Any) -> int:
        """Return existing user forum topic ID or create & persist a new one."""
        rec = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.get_user_by_id, user.id
        )
        if rec is not None and rec.message_thread_id:
            return rec.message_thread_id

        chat_id = self.runtime.admin_group_id
        topic_name = f"工单{random.randint(10000, 99999)}|{user.full_name}|{user.id}"
        forum = await context.bot.create_forum_topic(chat_id, name=topic_name)
        new_thread_id = int(forum.message_thread_id)

        effective_thread_id = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.assign_user_thread_if_unset,
            user.id,
            new_thread_id,
        )
        await self.runtime.db_manager.run(
            self.runtime.ticket_repo.set_topic_status,
            effective_thread_id,
            "opened",
        )

        await context.bot.send_message(
            chat_id,
            f"新的用户 {mention_html(user.id, user.full_name)} 开始了一个新的会话。",
            message_thread_id=effective_thread_id,
            parse_mode="HTML",
        )
        await self.send_contact_card(
            chat_id=chat_id,
            message_thread_id=effective_thread_id,
            user=user,
            context=context,
        )
        return effective_thread_id

    async def handle_topic_service_message(
        self,
        *,
        update: Any,
        user_id: int,
        context: Any,
    ) -> bool:
        """Handle forum topic created/closed/reopened system messages. Returns True if handled."""
        msg = update.message
        thread_id = int(msg.message_thread_id)

        if getattr(msg, "forum_topic_created", None):
            await self.runtime.db_manager.run(
                self.runtime.ticket_repo.set_topic_status, thread_id, "opened"
            )
            return True

        if getattr(msg, "forum_topic_closed", None):
            await context.bot.send_message(
                user_id, "对话已经结束。对方已经关闭了对话。你的留言将被忽略。"
            )
            await self.runtime.db_manager.run(
                self.runtime.ticket_repo.set_topic_status, thread_id, "closed"
            )
            return True

        if getattr(msg, "forum_topic_reopened", None):
            await context.bot.send_message(
                user_id, "对方重新打开了对话。可以继续对话了。"
            )
            await self.runtime.db_manager.run(
                self.runtime.ticket_repo.set_topic_status, thread_id, "opened"
            )
            return True

        return False
