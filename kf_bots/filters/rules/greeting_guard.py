"""Global meaningless greeting guard (replies friendly hint on plain text only)."""

from __future__ import annotations

from kf_bots.common.config_schema import GreetingGuardConfig
from kf_bots.filters.base import BaseFilterRule
from kf_bots.filters.models import FilterAction, FilterContext, FilterDecision, FilterStage


class GreetingGuardRule(BaseFilterRule):
    name = "greeting_guard"
    stage = FilterStage.PRE_FORWARD
    priority = 50

    def __init__(self, cfg: GreetingGuardConfig):
        self.cfg = cfg
        self._exact_set = frozenset(cfg.exact_words)
        self._action = FilterAction(cfg.action)

    def evaluate(self, ctx: FilterContext) -> FilterDecision:
        if not self.cfg.enabled or ctx.is_admin or not self._exact_set:
            return FilterDecision.allow(self.name)

        for scope, content in ctx.content_for_scopes(self.cfg.scopes):
            if content.lower() in self._exact_set:
                return FilterDecision(
                    matched=True,
                    rule_name=self.name,
                    action=self._action,
                    reason=f"meaningless greeting in {scope}: {content!r}",
                    reply_html=self.cfg.reply_html,
                    block_media_group=False,
                )
        return FilterDecision.allow(self.name)
