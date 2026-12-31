"""Unified multi-bot logging with contextvars bot_id tagging and daily rotation."""

from __future__ import annotations

import logging
import sys
from contextlib import contextmanager
from contextvars import ContextVar, Token
from logging.handlers import TimedRotatingFileHandler
from typing import Iterator

from .config_schema import LoggingConfig

bot_id_var: ContextVar[str] = ContextVar("bot_id", default="system")

LOG_FORMAT = "%(asctime)s [%(levelname)s] [%(bot_id)s] [%(name)s] %(message)s"


class BotContextFilter(logging.Filter):
    """Attach the active async task's bot_id to every LogRecord."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "bot_id"):
            record.bot_id = bot_id_var.get()
        return True


def set_current_bot_id(bot_id: str) -> Token[str]:
    """Bind bot_id to the current asyncio Task / thread context."""
    return bot_id_var.set(bot_id)


@contextmanager
def bot_log_context(bot_id: str) -> Iterator[None]:
    """Temporarily bind bot_id for logging within a block."""
    token = bot_id_var.set(bot_id)
    try:
        yield
    finally:
        bot_id_var.reset(token)


def get_bot_logger(name: str, bot_id: str | None = None) -> logging.Logger | logging.LoggerAdapter:
    """Return a logger optionally bound to a fixed bot_id."""
    base = logging.getLogger(name)
    if bot_id is None:
        return base
    return logging.LoggerAdapter(base, {"bot_id": bot_id})


def setup_logging(cfg: LoggingConfig) -> logging.Logger:
    """Configure root logging with rotating file handler, console handler, and bot_id filter."""
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    log_path = cfg.log_dir / cfg.file_name

    level = getattr(logging, cfg.level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    # Clear existing handlers to make setup idempotent across restarts/tests
    for old_handler in list(root.handlers):
        root.removeHandler(old_handler)
        try:
            old_handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(LOG_FORMAT)
    ctx_filter = BotContextFilter()

    file_handler = TimedRotatingFileHandler(
        filename=str(log_path),
        when="midnight",
        interval=1,
        backupCount=cfg.backup_days,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(ctx_filter)
    root.addHandler(file_handler)

    if cfg.console_enabled:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(ctx_filter)
        root.addHandler(stream_handler)

    # Suppress verbose HTTP logs to avoid leaking Telegram Bot Tokens in request URLs
    logging.getLogger("httpx").setLevel(logging.ERROR)
    logging.getLogger("httpcore").setLevel(logging.ERROR)
    logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)

    return logging.getLogger("kf_bots")
