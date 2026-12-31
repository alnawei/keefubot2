"""Global media type filter (blocks spam Stickers, GIF animations, Dice, etc.)."""

from __future__ import annotations

from kf_bots.common.config_schema import MediaTypeFilterConfig
from kf_bots.filters.base import BaseFilterRule
from kf_bots.filters.models import FilterAction, FilterContext, FilterDecision, FilterStage


class MediaTypeFilterRule(BaseFilterRule):
    name = "media_type_filter"
    stage = FilterStage.PRE_MENU
    priority = 15

    def __init__(self, cfg: MediaTypeFilterConfig):
        self.cfg = cfg
        self._action = FilterAction(cfg.action)

    def evaluate(self, ctx: FilterContext) -> FilterDecision:
        if not self.cfg.enabled or ctx.is_admin:
            return FilterDecision.allow(self.name)
        if not ctx.media_type:
            return FilterDecision.allow(self.name)

        if ctx.media_type.lower() in self.cfg.blocked_types:
            reply_html = (
                self.cfg.reply_html
                if self._action == FilterAction.REPLY_AND_DROP and self.cfg.reply_html
                else None
            )
            return FilterDecision(
                matched=True,
                rule_name=self.name,
                action=self._action,
                reason=f"blocked media_type={ctx.media_type}",
                reply_html=reply_html,
                block_media_group=False,
            )

        return FilterDecision.allow(self.name)
