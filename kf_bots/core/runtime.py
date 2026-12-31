"""Per-bot immutable dependency container (injected into handlers, never pickled)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kf_bots.bots.base import BaseBotPlugin
from kf_bots.common.config_schema import BotInstanceConfig, GlobalFiltersConfig
from kf_bots.database.manager import DatabaseManager
from kf_bots.database.repository import TicketRepository
from kf_bots.filters.pipeline import GlobalFilterEngine
from kf_bots.queue.durable_queue import DurableUpdateQueue


@dataclass(frozen=True)
class BotRuntime:
    """Isolated runtime dependencies for a single bot instance.

    Passed via service instance attributes / closures rather than application.bot_data
    so PicklePersistence never attempts to serialize engines, queues, or loggers.
    """

    instance_cfg: BotInstanceConfig
    global_filters: GlobalFiltersConfig
    filter_engine: GlobalFilterEngine
    db_manager: DatabaseManager
    ticket_repo: TicketRepository
    queue: DurableUpdateQueue | None
    plugin: BaseBotPlugin

    @property
    def bot_id(self) -> str:
        return self.instance_cfg.id

    @property
    def admin_group_id(self) -> int:
        return self.instance_cfg.admin_group_id

    @property
    def admin_user_ids(self) -> tuple[int, ...]:
        return self.instance_cfg.admin_user_ids

    @property
    def support_contact(self) -> str:
        return self.instance_cfg.support_contact

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and int(user_id) in self.instance_cfg.admin_user_ids
