"""Instance-scoped PTB JobQueue helpers."""

from __future__ import annotations

import datetime
import logging
from typing import Any

log = logging.getLogger(__name__)


async def _delete_message_cb(context: Any) -> None:
    job = context.job
    data = job.data
    msg_id = data["msg_id"] if isinstance(data, dict) else data
    try:
        await context.bot.delete_message(job.chat_id, msg_id)
    except Exception:
        log.debug("Failed to auto-delete message chat=%s msg=%s", job.chat_id, msg_id)


async def delete_message_later(
    bot_id: str,
    delay: float,
    chat_id: int,
    msg_id: int,
    context: Any,
) -> str:
    name = f"{bot_id}:deljob:{chat_id}:{msg_id}"
    if getattr(context, "job_queue", None) is None:
        return name
    remove_job_if_exists(name, context)
    context.job_queue.run_once(
        _delete_message_cb,
        delay,
        chat_id=chat_id,
        name=name,
        data={"msg_id": msg_id},
    )
    return name


async def _ban_user_cb(context: Any) -> None:
    job = context.job
    data = job.data
    user_id = int(data["user_id"])
    minutes = int(data["minutes"])
    ban_until = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=minutes)
    await context.bot.ban_chat_member(job.chat_id, user_id, until_date=ban_until)


async def ban_user_later(
    bot_id: str,
    delay: float,
    chat_id: int,
    user_id: int,
    minutes: int,
    context: Any,
) -> str:
    name = f"{bot_id}:banjob:{chat_id}:{user_id}"
    remove_job_if_exists(name, context)
    context.job_queue.run_once(
        _ban_user_cb,
        delay,
        chat_id=chat_id,
        name=name,
        data={"user_id": user_id, "minutes": minutes},
    )
    return name


def remove_job_if_exists(name: str, context: Any) -> bool:
    """Remove scheduled jobs matching name. Returns True if any were removed."""
    if getattr(context, "job_queue", None) is None:
        return False
    current_jobs = context.job_queue.get_jobs_by_name(name)
    if not current_jobs:
        return False
    for job in current_jobs:
        job.schedule_removal()
    return True
