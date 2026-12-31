"""Global spam heuristic filter (repeated message flood & oversized text)."""

from __future__ import annotations

import hashlib

from kf_bots.common.config_schema import SpamFilterConfig
from kf_bots.filters.base import BaseFilterRule
from kf_bots.filters.models import FilterAction, FilterContext, FilterDecision, FilterStage

_RECENT_KEY = "_spam_recent"


class SpamFilterRule(BaseFilterRule):
    """Runs in PRE_FORWARD so normal repeated clicks on Bot1/Bot2 menus are never disrupted."""

    name = "spam_filter"
    stage = FilterStage.PRE_FORWARD
    priority = 45

    def __init__(self, cfg: SpamFilterConfig):
        self.cfg = cfg
        self._action = FilterAction(cfg.action)

    def evaluate(self, ctx: FilterContext) -> FilterDecision:
        if not self.cfg.enabled or ctx.is_admin:
            return FilterDecision.allow(self.name)

        content = (ctx.text or ctx.caption or "").strip()
        if not content:
            return FilterDecision.allow(self.name)

        if self.cfg.max_text_length > 0 and len(content) > self.cfg.max_text_length:
            return FilterDecision(
                matched=True,
                rule_name=self.name,
                action=self._action,
                reason=f"text length {len(content)} exceeds limit {self.cfg.max_text_length}",
                block_media_group=self.cfg.block_media_group,
            )

        if self.cfg.max_repeat_count > 0:
            cutoff = ctx.now - self.cfg.repeat_window_seconds
            digest = hashlib.sha256(content.lower().encode("utf-8")).hexdigest()[:16]
            raw_history = ctx.user_data.get(_RECENT_KEY)
            history: list[tuple[float, str, int]] = []
            if isinstance(raw_history, list):
                for entry in raw_history:
                    if not isinstance(entry, (tuple, list)) or len(entry) < 2:
                        continue
                    ts = float(entry[0])
                    if ts < cutoff:
                        continue
                    h = str(entry[1])
                    mid = int(entry[2]) if len(entry) >= 3 else -1
                    history.append((ts, h, mid))

            # Do not double-count durable-queue retries of the exact same message_id
            is_retry = (
                ctx.message_id > 0
                and any(mid == ctx.message_id and h == digest for _ts, h, mid in history)
            )
            if not is_retry:
                history.append((ctx.now, digest, ctx.message_id))
            # Bound list length to keep PicklePersistence compact
            if len(history) > 32:
                history = history[-32:]
            ctx.user_data[_RECENT_KEY] = history

            same_count = sum(1 for _ts, h, _mid in history if h == digest)
            if same_count >= self.cfg.max_repeat_count:
                return FilterDecision(
                    matched=True,
                    rule_name=self.name,
                    action=self._action,
                    reason=(
                        f"repeated identical message {same_count} times "
                        f"within {self.cfg.repeat_window_seconds}s"
                    ),
                    block_media_group=self.cfg.block_media_group,
                )

        return FilterDecision.allow(self.name)
