"""Unified error handler with durable queue retry feedback."""

from __future__ import annotations

import logging
from typing import Any

from kf_bots.core.runtime import BotRuntime

log = logging.getLogger(__name__)

# Non-retryable client/business errors that should NOT loop forever in durable_queue
_NON_RETRYABLE_ERROR_NAMES = frozenset({"BadRequest", "Forbidden"})


def is_retryable_telegram_error(exc: BaseException) -> bool:
    if is_non_retryable_error(exc):
        return False
    cls_names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(cls_names.intersection({"TimedOut", "NetworkError", "RetryAfter"}))


def is_non_retryable_error(exc: BaseException) -> bool:
    cls_names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(cls_names.intersection(_NON_RETRYABLE_ERROR_NAMES))


class CoreErrorHandler:
    """PTB error_handler bound to a single BotRuntime.

    Logs full diagnostics with [bot_id] context and notifies DurableUpdateQueue
    so retryable handler failures are re-queued with exponential backoff instead
    of being silently marked done.
    """

    def __init__(self, runtime: BotRuntime):
        self.runtime = runtime

    async def handle_error(self, update: object, context: Any) -> None:
        err = getattr(context, "error", None)
        update_id = getattr(update, "update_id", None)

        if err is not None and is_retryable_telegram_error(err):
            log.warning(
                "Transient Telegram error while handling update=%s (will retry): %r",
                update_id,
                err,
            )
        else:
            log.error(
                "Exception while handling update=%s: %r",
                update_id,
                err,
                exc_info=err,
            )

        if update_id is None or self.runtime.queue is None or err is None:
            return

        if is_non_retryable_error(err):
            log.warning(
                "Skipping durable retry for non-retryable error on update %s: %r",
                update_id,
                err,
            )
            return

        retry_after = getattr(err, "retry_after", None)
        self.runtime.queue.mark_update_failed(
            int(update_id),
            repr(err),
            retry_after=retry_after,
        )
