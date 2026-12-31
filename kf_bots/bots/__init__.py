"""Bot business plugins package (strictly decoupled from core runtime)."""

from .base import BaseBotPlugin, NullBotPlugin
from .registry import PLUGIN_REGISTRY, create_plugin, list_registered_plugins

__all__ = [
    "BaseBotPlugin",
    "NullBotPlugin",
    "PLUGIN_REGISTRY",
    "create_plugin",
    "list_registered_plugins",
]
