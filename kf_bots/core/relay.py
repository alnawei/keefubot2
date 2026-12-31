"""Unified bidirectional customer support relay (user <-> admin forum group)."""

from __future__ import annotations

import logging
from typing import Any

from telegram.error import BadRequest

from kf_bots.core.error_handler import is_retryable_telegram_error
from kf_bots.core.forum import ForumService
from kf_bots.core.media_group import MediaGroupService
from kf_bots.core.runtime import BotRuntime
from kf_bots.filters.models import FilterAction, FilterContext, FilterDecision

log = logging.getLogger(__name__)


class RelayService:
    """Orchestrates global filtering, plugin menu dispatch, and u2a/a2u forwarding."""

    def __init__(
        self,
        runtime: BotRuntime,
        forum: ForumService,
        media_groups: MediaGroupService,
    ):
        self.runtime = runtime
        self.forum = forum
        self.media_groups = media_groups

    @staticmethod
    def _detect_media_type(msg: Any, *, is_text: bool) -> str | None:
        if is_text:
            return None
        # Check sticker/animation/dice BEFORE document because Telegram attaches
        # both msg.animation and msg.document on GIF messages.
        for attr in (
            "sticker",
            "animation",
            "dice",
            "video_note",
            "photo",
            "video",
            "document",
            "voice",
            "audio",
            "game",
            "poll",
        ):
            if getattr(msg, attr, None):
                return attr
        return None

    def _build_filter_context(
        self, update: Any, context: Any, *, is_text: bool
    ) -> FilterContext:
        msg = update.message
        user = update.effective_user
        return FilterContext(
            bot_id=self.runtime.bot_id,
            user_id=int(user.id),
            chat_id=int(update.effective_chat.id),
            message_id=int(msg.message_id),
            text=(msg.text or "") if is_text else "",
            caption=(msg.caption or "") if not is_text else "",
            media_type=self._detect_media_type(msg, is_text=is_text),
            media_group_id=str(msg.media_group_id) if msg.media_group_id else None,
            is_admin=self.runtime.is_admin(user.id),
            user_data=context.user_data,
        )

    async def _apply_filter_decision(
        self,
        decision: FilterDecision,
        ctx: FilterContext,
        update: Any,
        context: Any,
    ) -> bool:
        """Apply filter outcome. Returns True if message was blocked and processing must stop."""
        if not decision.matched:
            return False

        if decision.block_media_group and ctx.media_group_id is not None:
            self.media_groups.cancel_pending_album(
                from_chat_id=ctx.chat_id,
                target_id=self.runtime.admin_group_id,
                direction="u2a",
                media_group_id=ctx.media_group_id,
                context=context,
            )

        if decision.action == FilterAction.REPLY_AND_DROP and decision.reply_html:
            await update.message.reply_html(decision.reply_html)
        return True

    async def _match_and_send_auto_reply(self, update: Any, context: Any) -> bool:
        """Evaluate per-bot YAML auto_replies rules. Returns True if message should stop here."""
        rules = self.runtime.instance_cfg.auto_replies
        if not rules:
            return False

        norm_text = (update.message.text or "").strip().lower()
        if not norm_text:
            return False

        for rule in rules:
            if not rule.enabled:
                continue
            matched = (
                (norm_text in rule.triggers)
                if rule.match == "exact"
                else any(t in norm_text for t in rule.triggers)
            )
            if not matched:
                continue

            reply_markup = None
            if rule.buttons:
                from telegram import InlineKeyboardButton, InlineKeyboardMarkup

                reply_markup = InlineKeyboardMarkup(
                    [[InlineKeyboardButton(b.text, url=b.url)] for b in rule.buttons]
                )

            await update.message.reply_html(
                rule.reply_html,
                reply_markup=reply_markup,
                disable_web_page_preview=rule.disable_web_page_preview,
            )
            return not rule.forward_to_admin

        return False

    async def handle_private_text(self, update: Any, context: Any) -> None:
        """Private text pipeline: Pre-Menu Filter -> Bot Plugin Menu -> Auto-Reply -> Pre-Forward -> Relay."""
        ctx = self._build_filter_context(update, context, is_text=True)

        # Stage 1: Global strong risk control (blacklist, media_type, ad, sensitive word)
        pre_decision = self.runtime.filter_engine.evaluate_pre_menu(ctx)
        if await self._apply_filter_decision(pre_decision, ctx, update, context):
            return

        # Stage 2a: Bot-specific business menu (Bot1 / Bot2 / Bot3 independent menus & quotes)
        handled_by_plugin = await self.runtime.plugin.handle_private_text(
            update, context, self.runtime
        )
        if handled_by_plugin:
            return

        # Stage 2b: Bot-specific configurable auto-reply rules (config/instances/<bot>.yaml)
        if await self._match_and_send_auto_reply(update, context):
            return

        # Stage 3: Customer support admission (spam, greeting guard, rate limit)
        fwd_decision = self.runtime.filter_engine.evaluate_pre_forward(ctx)
        if await self._apply_filter_decision(fwd_decision, ctx, update, context):
            return

        # Human verification gate (holds incoming message & auto-replays after pass)
        if not await self.runtime.filter_engine.captcha.ensure_human(
            bot_id=self.runtime.bot_id,
            update=update,
            context=context,
            is_admin=ctx.is_admin,
        ):
            return

        await self._forward_user_to_admin(update, context)

    async def handle_private_media(self, update: Any, context: Any) -> None:
        """Private media/file pipeline: Pre-Menu Filter (caption & album block) -> Pre-Forward -> Relay."""
        ctx = self._build_filter_context(update, context, is_text=False)

        # Stage 1: Global strong risk control (covers caption ads & cancels pending album immediately)
        pre_decision = self.runtime.filter_engine.evaluate_pre_menu(ctx)
        if await self._apply_filter_decision(pre_decision, ctx, update, context):
            return

        # Drop delayed/out-of-order clean photos belonging to an already-blocked album
        if ctx.media_group_id is not None and self.runtime.filter_engine.is_media_group_blocked(
            context.user_data, ctx.media_group_id, consume=False
        ):
            log.info(
                "Dropping photo in already-blocked album user_id=%s media_group_id=%s",
                ctx.user_id,
                ctx.media_group_id,
            )
            return

        # Stage 3: Spam & album-exempt rate limit (greeting guard skips media automatically)
        fwd_decision = self.runtime.filter_engine.evaluate_pre_forward(ctx)
        if await self._apply_filter_decision(fwd_decision, ctx, update, context):
            return

        # Human verification gate (holds incoming message & auto-replays after pass)
        if not await self.runtime.filter_engine.captcha.ensure_human(
            bot_id=self.runtime.bot_id,
            update=update,
            context=context,
            is_admin=ctx.is_admin,
        ):
            return

        await self._forward_user_to_admin(update, context)

    async def replay_held_messages(self, update: Any, context: Any) -> int:
        """Replay messages held before captcha verification in original order."""
        held = self.runtime.filter_engine.captcha.pop_valid_held_messages(
            context.user_data
        )
        if not held:
            return 0

        user = update.effective_user
        if user is None:
            return 0

        admin_group_id = self.runtime.admin_group_id
        user_rec = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.upsert_user,
            user_id=user.id,
            first_name=user.first_name,
            last_name=getattr(user, "last_name", None),
            username=getattr(user, "username", None),
            is_premium=getattr(user, "is_premium", None),
        )
        message_thread_id = user_rec.message_thread_id
        if message_thread_id:
            status = await self.runtime.db_manager.run(
                self.runtime.ticket_repo.get_topic_status, message_thread_id
            )
            if status == "closed":
                return 0
        if not message_thread_id:
            message_thread_id = await self.forum.ensure_user_topic(
                user=user, context=context
            )

        replayed = 0
        chat = None
        for item in held:
            try:
                from_chat_id = int(item["chat_id"])
                msg_id = int(item["message_id"])
                media_group_id = item.get("media_group_id")
                if media_group_id:
                    await self.media_groups.stage_and_schedule(
                        from_chat_id=from_chat_id,
                        target_id=admin_group_id,
                        message_id=msg_id,
                        media_group_id=str(media_group_id),
                        direction="u2a",
                        caption_html=item.get("caption_html"),
                        context=context,
                    )
                    replayed += 1
                    continue

                params: dict[str, Any] = {"message_thread_id": message_thread_id}
                reply_to_id = item.get("reply_to_message_id")
                if reply_to_id is not None:
                    group_msg_id = await self.runtime.db_manager.run(
                        self.runtime.ticket_repo.find_group_message_id,
                        user_id=user.id,
                        user_chat_message_id=int(reply_to_id),
                    )
                    if group_msg_id is not None:
                        params["reply_to_message_id"] = group_msg_id

                if chat is None:
                    chat = await context.bot.get_chat(admin_group_id)
                sent_msg = await chat.send_copy(from_chat_id, msg_id, **params)
                await self.runtime.db_manager.run(
                    self.runtime.ticket_repo.save_message_map,
                    user_id=user.id,
                    user_chat_message_id=msg_id,
                    group_chat_message_id=sent_msg.message_id,
                )
                replayed += 1
            except Exception as exc:
                log.warning(
                    "Failed replaying held message user_id=%s msg_id=%s: %s",
                    user.id,
                    item.get("message_id"),
                    exc,
                )
        return replayed

    async def _forward_user_to_admin(self, update: Any, context: Any) -> None:
        user = update.effective_user
        msg = update.message
        admin_group_id = self.runtime.admin_group_id

        user_rec = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.upsert_user,
            user_id=user.id,
            first_name=user.first_name,
            last_name=getattr(user, "last_name", None),
            username=getattr(user, "username", None),
            is_premium=getattr(user, "is_premium", None),
        )

        message_thread_id = user_rec.message_thread_id
        if message_thread_id:
            status = await self.runtime.db_manager.run(
                self.runtime.ticket_repo.get_topic_status, message_thread_id
            )
            if status == "closed":
                await msg.reply_html(
                    "客服已经关闭对话。如需联系，请利用其他途径联络客服回复和你的对话。"
                )
                return

        if not message_thread_id:
            message_thread_id = await self.forum.ensure_user_topic(
                user=user, context=context
            )

        params: dict[str, Any] = {"message_thread_id": message_thread_id}
        if msg.reply_to_message:
            group_msg_id = await self.runtime.db_manager.run(
                self.runtime.ticket_repo.find_group_message_id,
                user_id=user.id,
                user_chat_message_id=msg.reply_to_message.message_id,
            )
            if group_msg_id is not None:
                params["reply_to_message_id"] = group_msg_id

        try:
            if msg.media_group_id:
                await self.media_groups.stage_and_schedule(
                    from_chat_id=msg.chat.id,
                    target_id=admin_group_id,
                    message_id=msg.message_id,
                    media_group_id=msg.media_group_id,
                    direction="u2a",
                    caption_html=getattr(msg, "caption_html", None),
                    context=context,
                )
                return

            chat = await context.bot.get_chat(admin_group_id)
            sent_msg = await chat.send_copy(
                update.effective_chat.id, msg.message_id, **params
            )
            await self.runtime.db_manager.run(
                self.runtime.ticket_repo.save_message_map,
                user_id=user.id,
                user_chat_message_id=msg.message_id,
                group_chat_message_id=sent_msg.message_id,
            )

        except BadRequest:
            if self.runtime.instance_cfg.delete_topic_as_forever_ban:
                await msg.reply_html(
                    "发送失败，你的对话已经被客服删除。请联系客服重新打开对话。"
                )
            else:
                await self.runtime.db_manager.run(
                    self.runtime.ticket_repo.set_user_thread_id, user.id, 0
                )
                await msg.reply_html(
                    "发送失败，你的对话已经被客服删除。请再发送一条消息用来激活对话。"
                )
        except Exception as exc:
            if is_retryable_telegram_error(exc):
                # Re-raise silently so CoreErrorHandler queues exponential-backoff retry
                raise
            await msg.reply_html(
                f"发送失败: {exc}\n请联系 {self.runtime.support_contact} 汇报这个错误。谢谢"
            )
            raise

    async def handle_admin_to_user(self, update: Any, context: Any) -> None:
        """Forward messages from this bot's dedicated admin forum topic back to the user."""
        if int(update.effective_chat.id) != self.runtime.admin_group_id:
            return

        msg = update.message
        if msg is None or not msg.message_thread_id:
            return

        admin_user = update.effective_user
        if admin_user is not None:
            await self.runtime.db_manager.run(
                self.runtime.ticket_repo.upsert_user,
                user_id=admin_user.id,
                first_name=admin_user.first_name,
                last_name=getattr(admin_user, "last_name", None),
                username=getattr(admin_user, "username", None),
                is_premium=getattr(admin_user, "is_premium", None),
            )

        thread_id = int(msg.message_thread_id)
        target_user = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.get_user_by_thread_id, thread_id
        )
        if target_user is None:
            log.debug("Ignoring admin group message for unknown thread_id=%s", thread_id)
            return

        target_user_id = target_user.user_id

        if await self.forum.handle_topic_service_message(
            update=update, user_id=target_user_id, context=context
        ):
            return

        topic_status = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.get_topic_status, thread_id
        )
        if topic_status == "closed":
            await msg.reply_html("对话已经结束。希望和对方联系，需要打开对话。")
            return

        params: dict[str, Any] = {}
        if msg.reply_to_message:
            user_msg_id = await self.runtime.db_manager.run(
                self.runtime.ticket_repo.find_user_message_id,
                user_id=target_user_id,
                group_chat_message_id=msg.reply_to_message.message_id,
            )
            if user_msg_id is not None:
                params["reply_to_message_id"] = user_msg_id

        try:
            if msg.media_group_id:
                await self.media_groups.stage_and_schedule(
                    from_chat_id=msg.chat.id,
                    target_id=target_user_id,
                    message_id=msg.message_id,
                    media_group_id=msg.media_group_id,
                    direction="a2u",
                    caption_html=getattr(msg, "caption_html", None),
                    context=context,
                )
                return

            chat = await context.bot.get_chat(target_user_id)
            sent_msg = await chat.send_copy(
                update.effective_chat.id, msg.message_id, **params
            )
            await self.runtime.db_manager.run(
                self.runtime.ticket_repo.save_message_map,
                user_id=target_user_id,
                user_chat_message_id=sent_msg.message_id,
                group_chat_message_id=msg.message_id,
            )
        except Exception as exc:
            if is_retryable_telegram_error(exc):
                raise
            await msg.reply_html(
                f"发送失败: {exc}\n请联系 {self.runtime.support_contact} 汇报这个错误。谢谢"
            )
            raise
