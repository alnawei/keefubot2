"""Global advertisement content filter (exact / contains / regex on text & caption)."""

from __future__ import annotations

from kf_bots.common.config_schema import AdFilterConfig
from kf_bots.filters.base import BaseFilterRule
from kf_bots.filters.models import FilterAction, FilterContext, FilterDecision, FilterStage
from kf_bots.filters.store import GlobalFilterStateStore


class AdFilterRule(BaseFilterRule):
    name = "ad_filter"
    stage = FilterStage.PRE_MENU
    priority = 20

    def __init__(
        self,
        cfg: AdFilterConfig,
        state_store: GlobalFilterStateStore | None = None,
    ):
        self.cfg = cfg
        self.state_store = state_store
        self._exact_set = frozenset(cfg.exact_words)
        self._action = FilterAction(cfg.action)

    def _effective_contains_words(self) -> tuple[str, ...]:
        if self.state_store is not None:
            return self.state_store.get_effective_contains_words(self.cfg.contains_words)
        return self.cfg.contains_words

    def evaluate(self, ctx: FilterContext) -> FilterDecision:
        if not self.cfg.enabled or ctx.is_admin:
            return FilterDecision.allow(self.name)

        contains_words = self._effective_contains_words()
        for scope, content in ctx.content_for_scopes(self.cfg.scopes):
            lowered = content.lower()
            if self._exact_set and lowered in self._exact_set:
                return FilterDecision(
                    matched=True,
                    rule_name=self.name,
                    action=self._action,
                    reason=f"exact ad match in {scope}: {content[:60]!r}",
                    block_media_group=self.cfg.block_media_group,
                )
            for kw in contains_words:
                if kw in lowered:
                    return FilterDecision(
                        matched=True,
                        rule_name=self.name,
                        action=self._action,
                        reason=f"contains ad keyword {kw!r} in {scope}",
                        block_media_group=self.cfg.block_media_group,
                    )
            for pattern in self.cfg.compiled_regexes:
                if pattern.search(content):
                    return FilterDecision(
                        matched=True,
                        rule_name=self.name,
                        action=self._action,
                        reason=f"regex ad match {pattern.pattern!r} in {scope}",
                        block_media_group=self.cfg.block_media_group,
                    )

        return FilterDecision.allow(self.name)
