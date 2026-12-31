"""Debounced media group aggregation with whole-album ad blocking."""

from __future__ import annotations

import logging
from typing import Any

from kf_bots.common.jobs import remove_job_if_exists
from kf_bots.core.runtime import BotRuntime

log = logging.getLogger(__name__)


class MediaGroupService:
    """Collects media group items and flushes them together after a debounce window.

    Debouncing guarantees that even if an album's photos arrive out-of-order or with
    network delay, any photo hitting an ad/spam rule cancels the pending send and blocks
    the entire album before a single photo is forwarded.
    """

    def __init__(self, runtime: BotRuntime, *, delay_seconds: float = 5.0):
        self.runtime = runtime
        self.delay_seconds = float(delay_seconds)

    def make_job_name(
        self,
        *,
        from_chat_id: int,
        target_id: int,
        direction: str,
        media_group_id: str | int,
    ) -> str:
        return (
            f"{self.runtime.bot_id}:mg:{int(from_chat_id)}:"
            f"{int(target_id)}:{direction}:{media_group_id}"
        )

    def cancel_pending_album(
        self,
        *,
        from_chat_id: int,
        target_id: int,
        direction: str,
        media_group_id: str | int,
        context: Any,
    ) -> bool:
        """Immediately cancel a scheduled album flush job if one exists."""
        name = self.make_job_name(
            from_chat_id=from_chat_id,
            target_id=target_id,
            direction=direction,
            media_group_id=media_group_id,
        )
        removed = remove_job_if_exists(name, context)
        if removed:
            log.info(
                "Cancelled pending media group flush job=%s due to filter block",
                name,
            )
        return removed

    async def stage_and_schedule(
        self,
        *,
        from_chat_id: int,
        target_id: int,
        message_id: int,
        media_group_id: str | int,
        direction: str,
        caption_html: str | None,
        context: Any,
    ) -> bool:
        """Stage a media item and schedule/debounce its group flush job.

        Returns False if the album is already marked blocked (nothing staged/scheduled).
        """
        str_gid = str(media_group_id)

        if direction == "u2a":
            user_data = getattr(context, "user_data", None)
            if isinstance(user_data, dict) and self.runtime.filter_engine.is_media_group_blocked(
                user_data, str_gid, consume=False
            ):
                log.info(
                    "Skipping already-blocked album photo user_id=%s media_group_id=%s",
                    from_chat_id,
                    str_gid,
                )
                return False

        await self.runtime.db_manager.run(
            self.runtime.ticket_repo.save_media_group_message,
            chat_id=int(from_chat_id),
            message_id=int(message_id),
            media_group_id=str_gid,
            is_header=False,
            caption_html=caption_html,
        )

        name = self.make_job_name(
            from_chat_id=from_chat_id,
            target_id=target_id,
            direction=direction,
            media_group_id=str_gid,
        )
        # Debounce: reset timer on each newly arriving item of the same album
        remove_job_if_exists(name, context)
        context.job_queue.run_once(
            self._send_media_group_cb,
            self.delay_seconds,
            chat_id=int(from_chat_id),
            name=name,
            data={
                "from_chat_id": int(from_chat_id),
                "target_id": int(target_id),
                "direction": direction,
                "media_group_id": str_gid,
            },
        )
        return True

    async def _send_media_group_cb(self, context: Any) -> None:
        data = context.job.data
        from_chat_id = int(data["from_chat_id"])
        target_id = int(data["target_id"])
        direction = str(data["direction"])
        media_group_id = str(data["media_group_id"])

        # Final safety check before sending: abort whole album if any item triggered ad/spam block
        if direction == "u2a":
            all_user_data = getattr(context.application, "user_data", {})
            user_data = all_user_data.get(from_chat_id, {})
            if self.runtime.filter_engine.is_media_group_blocked(
                user_data, media_group_id, consume=True
            ):
                log.info(
                    "Blocked whole ad/spam album before send user_id=%s media_group_id=%s",
                    from_chat_id,
                    media_group_id,
                )
                return

        message_ids = await self.runtime.db_manager.run(
            self.runtime.ticket_repo.list_media_group_message_ids,
            chat_id=from_chat_id,
            media_group_id=media_group_id,
        )
        if not message_ids:
            return

        chat = await context.bot.get_chat(target_id)
        if direction == "u2a":
            user_rec = await self.runtime.db_manager.run(
                self.runtime.ticket_repo.get_user_by_id, from_chat_id
            )
            if user_rec is None or not user_rec.message_thread_id:
                log.warning(
                    "Cannot flush u2a media group: user %s has no active topic",
                    from_chat_id,
                )
                return
            sents = await chat.send_copies(
                from_chat_id,
                message_ids,
                message_thread_id=user_rec.message_thread_id,
            )
            for sent, orig_msg_id in zip(sents, message_ids):
                await self.runtime.db_manager.run(
                    self.runtime.ticket_repo.save_message_map,
                    user_id=user_rec.user_id,
                    user_chat_message_id=orig_msg_id,
                    group_chat_message_id=sent.message_id,
                )
        else:
            sents = await chat.send_copies(from_chat_id, message_ids)
            for sent, orig_msg_id in zip(sents, message_ids):
                await self.runtime.db_manager.run(
                    self.runtime.ticket_repo.save_message_map,
                    user_id=target_id,
                    user_chat_message_id=sent.message_id,
                    group_chat_message_id=orig_msg_id,
                )
