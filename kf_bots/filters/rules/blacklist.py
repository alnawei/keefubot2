"""Global user blacklist rule (static config + dynamic cross-bot SQLite ban store)."""

from __future__ import annotations

from kf_bots.common.config_schema import BlacklistConfig
from kf_bots.filters.base import BaseFilterRule
from kf_bots.filters.models import FilterAction, FilterContext, FilterDecision, FilterStage
from kf_bots.filters.store import GlobalFilterStateStore


class BlacklistRule(BaseFilterRule):
    name = "blacklist"
    stage = FilterStage.PRE_MENU
    priority = 10

    def __init__(
        self,
        cfg: BlacklistConfig,
        state_store: GlobalFilterStateStore | None = None,
    ):
        self.cfg = cfg
        self.state_store = state_store

    def evaluate(self, ctx: FilterContext) -> FilterDecision:
        if not self.cfg.enabled or ctx.is_admin:
            return FilterDecision.allow(self.name)
        is_blocked = (
            self.state_store.is_banned(ctx.user_id, static_blocked=self.cfg.blocked_user_ids)
            if self.state_store is not None
            else (ctx.user_id in self.cfg.blocked_user_ids)
        )
        if is_blocked:
            return FilterDecision(
                matched=True,
                rule_name=self.name,
                action=FilterAction.SILENT_DROP,
                reason=f"user_id={ctx.user_id} in global blacklist",
                block_media_group=True,
            )
        return FilterDecision.allow(self.name)
