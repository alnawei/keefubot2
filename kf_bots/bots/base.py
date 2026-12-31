"""Standard business plugin interface for all bots on the unified core template."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from kf_bots.core.runtime import BotRuntime


class BaseBotPlugin(ABC):
    """Stateless business plugin contract.

    Plugins MUST NOT hold mutable per-instance state on self or module globals,
    because multiple instances (e.g. bot1 and bot3) can share the same plugin class
    while running with completely isolated BotRuntime objects.
    """

    plugin_name: str = "base"

    @abstractmethod
    def build_start_keyboard(self, runtime: "BotRuntime") -> Optional[Any]:
        """Return the ReplyKeyboardMarkup shown to regular users on /start."""

    @abstractmethod
    async def handle_private_text(
        self,
        update: Any,
        context: Any,
        runtime: "BotRuntime",
    ) -> bool:
        """Handle bot-specific text menu buttons.

        Return True if handled (stop processing); return False to fall through
        to the unified customer support forwarding pipeline.
        """

    def register_custom_handlers(self, application: Any, runtime: "BotRuntime") -> None:
        """Register bot-specific CallbackQueryHandlers or custom CommandHandlers."""
        return None


class NullBotPlugin(BaseBotPlugin):
    """Minimal no-op plugin used for core engine verification and smoke tests."""

    plugin_name = "null"

    def build_start_keyboard(self, runtime: "BotRuntime") -> Optional[Any]:
        return None

    async def handle_private_text(
        self,
        update: Any,
        context: Any,
        runtime: "BotRuntime",
    ) -> bool:
        return False
