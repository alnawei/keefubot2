"""Non-blocking durable Telegram update inbox and polling engine."""

from .durable_queue import DurableUpdateQueue, FatalBotError

__all__ = ["DurableUpdateQueue", "FatalBotError"]
