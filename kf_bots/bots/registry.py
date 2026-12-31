"""Central business plugin registry supporting independent & reusable bot plugins."""

from __future__ import annotations

from typing import Type

from kf_bots.bots.base import BaseBotPlugin
from kf_bots.bots.bot1 import Bot1Plugin
from kf_bots.bots.bot2 import Bot2Plugin
from kf_bots.bots.bot3 import Bot3Plugin

PLUGIN_REGISTRY: dict[str, Type[BaseBotPlugin]] = {
    "bot1": Bot1Plugin,
    "bot2": Bot2Plugin,
    "bot3": Bot3Plugin,
}


def list_registered_plugins() -> tuple[str, ...]:
    return tuple(sorted(PLUGIN_REGISTRY.keys()))


def create_plugin(plugin_name: str) -> BaseBotPlugin:
    plugin_cls = PLUGIN_REGISTRY.get(plugin_name)
    if plugin_cls is None:
        raise KeyError(
            f"Unknown bot plugin {plugin_name!r}. "
            f"Registered plugins: {sorted(PLUGIN_REGISTRY.keys())}"
        )
    return plugin_cls()
