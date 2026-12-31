"""Admin commands (/start health check, chunked /clear, rate-limited /broadcast)."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timedelta
from typing import Any

from aiolimiter import AsyncLimiter
from telegram.error import RetryAfter
from telegram.ext import ConversationHandler
from telegram.helpers import mention_html

from kf_bots.core.runtime import BotRuntime

log = logging.getLogger(__name__)
TELEGRAM_DELETE_MESSAGES_BATCH_LIMIT = 100


class AdminCommandService:
    """Unified /start, /clear (batched <=100), and rate-limited /broadcast commands."""

    def __init__(self, runtime: BotRuntime, *, broadcast_rate_per_sec: float = 20.0):
        self.runtime = runtime
        self.broadcast_rate_per_sec = float(broadcast_rate_per_sec)

    async def handle_start(self, update: Any, context: Any) -> Any:
        user = update.effective_user
        await self.runtime.db_manager.run(
            self.runtime.ticket_repo.upsert_user,
            user_id=user.id,
            first_name=user.first_name,
            last_name=getattr(user, "last_name", None),
            username=getattr(user, "username", None),
            is_premium=getattr(user, "is_premium", None),
        )

        if self.runtime.is_admin(user.id):
            log.info("%s(%s) is admin", user.first_name, user.id)
            try:
                bg = await context.bot.get_chat(self.runtime.admin_group_id)
                if bg.type in ("supergroup", "group"):
                    log.info("admin group is %s", bg.title)
            except Exception as exc:
                log.error("admin group error: %s", exc)
                await update.message.reply_html(
                    f"⚠️⚠️后台管理群组设置错误，请检查配置。⚠️⚠️\n"
                    f"你需要确保已经将机器人 @{context.bot.username} 邀请入管理群组并且给与了管理员权限。\n"
                    f"错误细节：{exc}\n"
                    f"请联系 {self.runtime.support_contact} 获取技术支持。"
                )
                return ConversationHandler.END

            await update.message.reply_html(
                f"你好管理员 {user.first_name}({user.id})\n\n"
                f"欢迎使用 {self.runtime.instance_cfg.app_name} 机器人。\n\n"
                f" 目前你的配置完全正确。可以在群组 <b> {bg.title} </b> 中使用机器人。"
            )
            return None

        reply_markup = self.runtime.plugin.build_start_keyboard(self.runtime)
        await update.message.reply_html(
            f"{mention_html(user.id, user.full_name)} 同学: \n\n"
            f"{self.runtime.instance_cfg.welcome_message}",
            reply_markup=reply_markup,
        )
        return None

    async def handle_clear(self, update: Any, context: Any) -> None:
        user = update.effective_user
        if not self.runtime.is_admin(user.id):
            await update.message.reply_html("你没有权限执行此操作。")
            return

        thread_id = update.message.message_thread_id
        if not thread_id:
            await update.message.reply_html("请在具体的用户工单话题中执行 /clear。")
            return

        await context.bot.delete_forum_topic(update.effective_chat.id, thread_id)
        if not self.runtime.instance_cfg.delete_user_message_on_clear_cmd:
            return

        target_user = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.get_user_by_thread_id, int(thread_id)
        )
        if target_user is None:
            return

        msg_ids = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.list_user_message_ids, target_user.user_id
        )
        # Telegram Bot API enforces a maximum of 100 message IDs per delete_messages call
        for idx in range(0, len(msg_ids), TELEGRAM_DELETE_MESSAGES_BATCH_LIMIT):
            chunk = msg_ids[idx : idx + TELEGRAM_DELETE_MESSAGES_BATCH_LIMIT]
            try:
                await context.bot.delete_messages(target_user.user_id, chunk)
            except Exception as exc:
                log.warning(
                    "Failed to delete message batch for user %s (%d msgs): %s",
                    target_user.user_id,
                    len(chunk),
                    exc,
                )

    async def handle_broadcast(self, update: Any, context: Any) -> None:
        user = update.effective_user
        if not self.runtime.is_admin(user.id):
            await update.message.reply_html("你没有权限执行此操作。")
            return

        if not update.message.reply_to_message:
            await update.message.reply_html(
                "这条指令需要回复一条消息，被回复的消息将被广播。"
            )
            return

        job_name = (
            f"{self.runtime.bot_id}:broadcast:"
            f"{update.effective_chat.id}:{update.message.reply_to_message.message_id}"
        )
        context.job_queue.run_once(
            self._broadcast_job,
            0,
            name=job_name,
            data={
                "source_chat_id": int(update.effective_chat.id),
                "source_message_id": int(update.message.reply_to_message.message_id),
                "notify_thread_id": update.message.message_thread_id,
            },
        )
        await update.message.reply_html("📢 广播任务已启动，正在按限速队列发送...")

    async def _broadcast_job(self, context: Any) -> dict[str, int]:
        payload = context.job.data
        source_chat_id = int(payload["source_chat_id"])
        source_message_id = int(payload["source_message_id"])
        notify_thread_id = payload.get("notify_thread_id")

        user_ids = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.list_all_user_ids
        )
        limiter = AsyncLimiter(self.broadcast_rate_per_sec, 1.0)
        success = 0
        failed = 0

        for uid in user_ids:
            if self.runtime.is_admin(uid):
                continue
            try:
                async with limiter:
                    chat = await context.bot.get_chat(uid)
                    await chat.send_copy(source_chat_id, source_message_id)
                success += 1
            except RetryAfter as exc:
                delay = exc.retry_after
                if isinstance(delay, timedelta):
                    delay = delay.total_seconds()
                await asyncio.sleep(max(0.5, float(delay)))
                try:
                    chat = await context.bot.get_chat(uid)
                    await chat.send_copy(source_chat_id, source_message_id)
                    success += 1
                except Exception:
                    failed += 1
            except Exception:
                failed += 1

        log.info("Broadcast finished: success=%d failed=%d", success, failed)
        try:
            await context.bot.send_message(
                source_chat_id,
                f"✅ 广播完成：成功 <b>{success}</b> 人，失败 <b>{failed}</b> 人。",
                message_thread_id=notify_thread_id,
                parse_mode="HTML",
            )
        except Exception:
            pass
        return {"success": success, "failed": failed}

    async def _resolve_target_user_id(
        self, update: Any, args: list[str]
    ) -> tuple[int | None, str]:
        """Resolve target user_id from command arg[0] or current forum topic.

        Returns (user_id, remaining_reason_text).
        """
        if args:
            raw_id = args[0].strip()
            if raw_id.isdigit():
                reason = " ".join(args[1:]).strip()
                return int(raw_id), reason
            # Non-numeric first arg inside a topic: treat entire args as ban reason
            thread_id = update.message.message_thread_id
            if thread_id:
                target_user = await self.runtime.db_manager.run(
                    self.runtime.ticket_repo.get_user_by_thread_id, int(thread_id)
                )
                if target_user is not None:
                    return int(target_user.user_id), " ".join(args).strip()
            return None, ""

        thread_id = update.message.message_thread_id
        if thread_id:
            target_user = await self.runtime.db_manager.run(
                self.runtime.ticket_repo.get_user_by_thread_id, int(thread_id)
            )
            if target_user is not None:
                return int(target_user.user_id), ""
        return None, ""

    async def handle_ban(self, update: Any, context: Any) -> None:
        """Globally ban a user across all bots (/ban [user_id] [reason])."""
        user = update.effective_user
        if not self.runtime.is_admin(user.id):
            await update.message.reply_html("你没有权限执行此操作。")
            return

        args = list(getattr(context, "args", None) or [])
        target_uid, reason = await self._resolve_target_user_id(update, args)
        if target_uid is None:
            await update.message.reply_html(
                "用法：在用户工单话题里直接发 <code>/ban [原因]</code>，或在群里发 <code>/ban 用户ID [原因]</code>。"
            )
            return

        if self.runtime.is_admin(target_uid):
            await update.message.reply_html("⚠️ 不能拉黑管理员账号。")
            return

        final_reason = reason or "管理员手动拉黑"
        self.runtime.filter_engine.ban_user(
            target_uid,
            reason=final_reason,
            source_bot=self.runtime.bot_id,
            banned_by=user.id,
        )
        await update.message.reply_html(
            f"🚫 已将用户 <code>{target_uid}</code> 加入<b>全局黑名单（全部 Bot 立即生效）</b>\n"
            f"原因：{html.escape(final_reason)}"
        )

    async def handle_unban(self, update: Any, context: Any) -> None:
        """Remove a user from the global blacklist (/unban [user_id])."""
        user = update.effective_user
        if not self.runtime.is_admin(user.id):
            await update.message.reply_html("你没有权限执行此操作。")
            return

        args = list(getattr(context, "args", None) or [])
        target_uid, _ = await self._resolve_target_user_id(update, args)
        if target_uid is None:
            await update.message.reply_html(
                "用法：在用户工单话题里直接发 <code>/unban</code>，或在群里发 <code>/unban 用户ID</code>。"
            )
            return

        removed = self.runtime.filter_engine.unban_user(target_uid, unbanned_by=user.id)
        if removed:
            await update.message.reply_html(
                f"✅ 已将用户 <code>{target_uid}</code> 移出全局黑名单（全部 Bot 已解除拦截）。"
            )
        else:
            await update.message.reply_html(
                f"ℹ️ 用户 <code>{target_uid}</code> 当前不在全局黑名单中。"
            )

    async def handle_banned(self, update: Any, context: Any) -> None:
        """List globally banned users (/banned [page])."""
        user = update.effective_user
        if not self.runtime.is_admin(user.id):
            await update.message.reply_html("你没有权限执行此操作。")
            return

        args = list(getattr(context, "args", None) or [])
        page = 1
        if args and args[0].isdigit():
            page = max(1, int(args[0]))
        page_size = 20
        offset = (page - 1) * page_size

        records, total = self.runtime.filter_engine.list_banned_users(
            limit=page_size, offset=offset
        )
        if total == 0:
            await update.message.reply_html("📋 当前全局黑名单为空。")
            return

        total_pages = max(1, (total + page_size - 1) // page_size)
        lines = [f"🚫 <b>全局黑名单（共 {total} 人，第 {page}/{total_pages} 页）</b>"]
        for rec in records:
            ts_str = (
                datetime.fromtimestamp(rec.banned_at).strftime("%m-%d %H:%M")
                if rec.banned_at > 0
                else "静态配置"
            )
            lines.append(
                f"• <code>{rec.user_id}</code> [{html.escape(rec.source_bot)}] "
                f"{ts_str} - {html.escape(rec.reason[:80])}"
            )
        await update.message.reply_html("\n".join(lines))

    async def handle_addword(self, update: Any, context: Any) -> None:
        """Add a global ad keyword immediately active across all bots (/addword <词>)."""
        user = update.effective_user
        if not self.runtime.is_admin(user.id):
            await update.message.reply_html("你没有权限执行此操作。")
            return

        args = list(getattr(context, "args", None) or [])
        word = " ".join(args).strip()
        if not word:
            await update.message.reply_html("用法：<code>/addword 屏蔽词</code>")
            return
        if len(word) < 2:
            await update.message.reply_html("⚠️ 屏蔽词长度至少为 2 个字符，避免误杀正常消息。")
            return

        added = self.runtime.filter_engine.add_ad_word(
            word, source_bot=self.runtime.bot_id, added_by=user.id
        )
        if added:
            await update.message.reply_html(
                f"✅ 已添加全局广告屏蔽词：<code>{html.escape(word)}</code>\n"
                f"全部 Bot 立即生效，命中将静默丢弃并自动全局拉黑。"
            )
        else:
            await update.message.reply_html(
                f"ℹ️ 屏蔽词 <code>{html.escape(word)}</code> 已存在于全局广告词库中。"
            )

    async def handle_delword(self, update: Any, context: Any) -> None:
        """Remove a global ad keyword across all bots (/delword <词>)."""
        user = update.effective_user
        if not self.runtime.is_admin(user.id):
            await update.message.reply_html("你没有权限执行此操作。")
            return

        args = list(getattr(context, "args", None) or [])
        word = " ".join(args).strip()
        if not word:
            await update.message.reply_html("用法：<code>/delword 屏蔽词</code>")
            return

        removed = self.runtime.filter_engine.remove_ad_word(word, removed_by=user.id)
        if removed:
            await update.message.reply_html(
                f"✅ 已从全局广告词库移除：<code>{html.escape(word)}</code>（全部 Bot 立即生效）。"
            )
        else:
            await update.message.reply_html(
                f"ℹ️ 全局广告词库中未找到：<code>{html.escape(word)}</code>。"
            )

    async def handle_words(self, update: Any, context: Any) -> None:
        """Show all currently active global ad words (/words)."""
        user = update.effective_user
        if not self.runtime.is_admin(user.id):
            await update.message.reply_html("你没有权限执行此操作。")
            return

        words = self.runtime.filter_engine.list_ad_words()
        if not words:
            await update.message.reply_html("📚 当前全局广告屏蔽词库为空。")
            return

        joined = "、".join(f"<code>{html.escape(w)}</code>" for w in words)
        text = (
            f"📚 <b>当前全局广告屏蔽词（共 {len(words)} 个，全部 Bot 共用）</b>\n\n"
            f"{joined}\n\n"
            f"管理命令：<code>/addword 词</code> | <code>/delword 词</code>"
        )
        if len(text) > 3900:
            text = text[:3850] + "\n...（已截断）"
        await update.message.reply_html(text)
