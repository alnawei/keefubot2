"""Standardized PTB Handler dispatcher binding core services + bot plugin."""

from __future__ import annotations

from typing import Any

from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from kf_bots.core.admin_commands import AdminCommandService
from kf_bots.core.error_handler import CoreErrorHandler
from kf_bots.core.forum import ForumService
from kf_bots.core.media_group import MediaGroupService
from kf_bots.core.relay import RelayService
from kf_bots.core.runtime import BotRuntime


def register_core_handlers(
    application: Any,
    runtime: BotRuntime,
    *,
    media_group_delay_seconds: float = 5.0,
    broadcast_rate_per_sec: float = 20.0,
) -> dict[str, Any]:
    """Register all standard core handlers and the bot's custom plugin handlers.

    Handler registration order:
    1. Private /start
    2. Private text (Pre-Menu filter -> Bot Plugin menu -> Pre-Forward filter -> Relay)
    3. Private media/files (Pre-Menu caption/album filter -> Pre-Forward filter -> Relay)
    4. Dedicated admin group messages (a2u relay & topic lifecycle)
    5. Dedicated admin group /clear and /broadcast
    6. Core exclusive ^vcode_ captcha callback (single query.answer())
    7. Bot plugin custom callbacks/commands (e.g. Bot2 inline menu buttons)
    8. Core unified error_handler (reports retryable failures to DurableUpdateQueue)
    """
    forum = ForumService(runtime)
    media_groups = MediaGroupService(runtime, delay_seconds=media_group_delay_seconds)
    relay = RelayService(runtime, forum, media_groups)
    admin_cmds = AdminCommandService(
        runtime, broadcast_rate_per_sec=broadcast_rate_per_sec
    )
    error_handler = CoreErrorHandler(runtime)

    admin_chat_filter = filters.Chat([runtime.admin_group_id])

    application.add_handler(
        CommandHandler("start", admin_cmds.handle_start, filters.ChatType.PRIVATE)
    )
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
            relay.handle_private_text,
        )
    )
    application.add_handler(
        MessageHandler(
            (~filters.COMMAND & ~filters.TEXT) & filters.ChatType.PRIVATE,
            relay.handle_private_media,
        )
    )
    application.add_handler(
        MessageHandler(
            ~filters.COMMAND & admin_chat_filter,
            relay.handle_admin_to_user,
        )
    )
    application.add_handler(
        CommandHandler("clear", admin_cmds.handle_clear, admin_chat_filter)
    )
    application.add_handler(
        CommandHandler("broadcast", admin_cmds.handle_broadcast, admin_chat_filter)
    )
    application.add_handler(
        CommandHandler("ban", admin_cmds.handle_ban, admin_chat_filter)
    )
    application.add_handler(
        CommandHandler("unban", admin_cmds.handle_unban, admin_chat_filter)
    )
    application.add_handler(
        CommandHandler("banned", admin_cmds.handle_banned, admin_chat_filter)
    )
    application.add_handler(
        CommandHandler("addword", admin_cmds.handle_addword, admin_chat_filter)
    )
    application.add_handler(
        CommandHandler("delword", admin_cmds.handle_delword, admin_chat_filter)
    )
    application.add_handler(
        CommandHandler("words", admin_cmds.handle_words, admin_chat_filter)
    )

    async def _handle_vcode_cb(update: Any, context: Any) -> None:
        await runtime.filter_engine.captcha.handle_vcode_callback(
            update=update,
            context=context,
            success_message=runtime.instance_cfg.captcha_success_message,
            on_verified_replay=relay.replay_held_messages,
        )

    application.add_handler(CallbackQueryHandler(_handle_vcode_cb, pattern="^vcode_"))

    # Let the independent business plugin register its own callbacks/commands
    runtime.plugin.register_custom_handlers(application, runtime)

    application.add_error_handler(error_handler.handle_error)

    return {
        "forum": forum,
        "media_groups": media_groups,
        "relay": relay,
        "admin_cmds": admin_cmds,
        "error_handler": error_handler,
    }
