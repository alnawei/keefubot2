"""Global message rate limit rule with same-media-group exemption."""

from __future__ import annotations

from kf_bots.common.config_schema import RateLimitConfig
from kf_bots.filters.base import BaseFilterRule
from kf_bots.filters.models import FilterAction, FilterContext, FilterDecision, FilterStage


class RateLimitRule(BaseFilterRule):
    name = "rate_limit"
    stage = FilterStage.PRE_FORWARD
    priority = 60

    def __init__(self, cfg: RateLimitConfig):
        self.cfg = cfg

    def evaluate(self, ctx: FilterContext) -> FilterDecision:
        if not self.cfg.enabled or ctx.is_admin or self.cfg.interval_seconds <= 0:
            return FilterDecision.allow(self.name)

        # Exempt durable-queue retries of the exact same message_id
        if (
            ctx.message_id > 0
            and ctx.message_id == ctx.user_data.get("_last_accepted_message_id")
        ):
            return FilterDecision.allow(self.name)

        # Exempt subsequent media items belonging to the same album so multi-photo uploads work smoothly
        if (
            self.cfg.exempt_same_media_group
            and ctx.media_group_id is not None
            and str(ctx.media_group_id) == str(ctx.user_data.get("_last_accepted_media_group_id", ""))
        ):
            return FilterDecision.allow(self.name)

        last_time = float(ctx.user_data.get("last_message_time", 0.0) or 0.0)
        if last_time > ctx.now - self.cfg.interval_seconds:
            return FilterDecision(
                matched=True,
                rule_name=self.name,
                action=FilterAction.REPLY_AND_DROP,
                reason=f"rate limited (< {self.cfg.interval_seconds}s)",
                reply_html=self.cfg.reply_html,
                block_media_group=False,
            )

        ctx.user_data["last_message_time"] = ctx.now
        if ctx.message_id > 0:
            ctx.user_data["_last_accepted_message_id"] = ctx.message_id
        if ctx.media_group_id is not None:
            ctx.user_data["_last_accepted_media_group_id"] = str(ctx.media_group_id)
        return FilterDecision.allow(self.name)
