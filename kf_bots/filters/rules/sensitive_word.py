"""Global sensitive word filter (exact / contains / regex on text & caption)."""

from __future__ import annotations

from kf_bots.common.config_schema import SensitiveWordConfig
from kf_bots.filters.base import BaseFilterRule
from kf_bots.filters.models import FilterAction, FilterContext, FilterDecision, FilterStage


class SensitiveWordRule(BaseFilterRule):
    name = "sensitive_word"
    stage = FilterStage.PRE_MENU
    priority = 30

    def __init__(self, cfg: SensitiveWordConfig):
        self.cfg = cfg
        self._exact_set = frozenset(cfg.exact_words)
        self._action = FilterAction(cfg.action)

    def evaluate(self, ctx: FilterContext) -> FilterDecision:
        if not self.cfg.enabled or ctx.is_admin:
            return FilterDecision.allow(self.name)

        for scope, content in ctx.content_for_scopes(self.cfg.scopes):
            lowered = content.lower()
            if self._exact_set and lowered in self._exact_set:
                return FilterDecision(
                    matched=True,
                    rule_name=self.name,
                    action=self._action,
                    reason=f"exact sensitive word in {scope}",
                    block_media_group=self.cfg.block_media_group,
                )
            for kw in self.cfg.contains_words:
                if kw in lowered:
                    return FilterDecision(
                        matched=True,
                        rule_name=self.name,
                        action=self._action,
                        reason=f"contains sensitive keyword {kw!r} in {scope}",
                        block_media_group=self.cfg.block_media_group,
                    )
            for pattern in self.cfg.compiled_regexes:
                if pattern.search(content):
                    return FilterDecision(
                        matched=True,
                        rule_name=self.name,
                        action=self._action,
                        reason=f"regex sensitive match {pattern.pattern!r} in {scope}",
                        block_media_group=self.cfg.block_media_group,
                    )

        return FilterDecision.allow(self.name)
