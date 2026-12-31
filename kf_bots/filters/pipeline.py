"""Global unified filtering pipeline shared identically by all bots."""

from __future__ import annotations

import logging
import time
from typing import Any, MutableMapping

from kf_bots.common.config_schema import GlobalFiltersConfig

from .base import BaseFilterRule
from .captcha import CaptchaService
from .models import FilterContext, FilterDecision, FilterStage
from .rules import (
    AdFilterRule,
    BlacklistRule,
    GreetingGuardRule,
    MediaTypeFilterRule,
    RateLimitRule,
    SensitiveWordRule,
    SpamFilterRule,
)
from .store import BanRecord, GlobalFilterStateStore

log = logging.getLogger(__name__)
DEFAULT_BLOCKED_MEDIA_GROUP_TTL_SECONDS = 120.0


class GlobalFilterEngine:
    """Single global filtering engine instantiated once from config/common/filters.yaml.

    All bot instances share this exact engine instance:
    - Identical wordlists, regexes, blacklist, spam, greeting, and rate limit rules.
    - Shared persistent global blacklist and dynamic ad words across all bots.
    - No per-bot rule overrides.
    - Per-user runtime state (rate limit timestamps, spam history, blocked media groups,
      captcha hold state) lives strictly inside each bot's isolated context.user_data.
    """

    def __init__(
        self,
        cfg: GlobalFiltersConfig,
        *,
        state_store: GlobalFilterStateStore | None = None,
    ):
        self.cfg = cfg
        self.state_store = (
            state_store
            if state_store is not None
            else GlobalFilterStateStore(cfg.state_db_path)
        )
        self.captcha = CaptchaService(cfg.captcha)
        self._rules: list[BaseFilterRule] = [
            BlacklistRule(cfg.blacklist, state_store=self.state_store),
            MediaTypeFilterRule(cfg.media_type_filter),
            AdFilterRule(cfg.ad_filter, state_store=self.state_store),
            SensitiveWordRule(cfg.sensitive_word),
            SpamFilterRule(cfg.spam_filter),
            GreetingGuardRule(cfg.greeting_guard),
            RateLimitRule(cfg.rate_limit),
        ]
        self._rules.sort(key=lambda r: r.priority)

    @property
    def rules(self) -> tuple[BaseFilterRule, ...]:
        return tuple(self._rules)

    def register_rule(self, rule: BaseFilterRule) -> None:
        """Register an additional global rule dynamically (extensibility hook)."""
        self._rules.append(rule)
        self._rules.sort(key=lambda r: r.priority)

    def close(self) -> None:
        self.state_store.close()

    # ---- Cross-bot Global Ban & Dynamic Ad Word API ----

    def is_user_banned(self, user_id: int) -> bool:
        return self.state_store.is_banned(
            user_id, static_blocked=self.cfg.blacklist.blocked_user_ids
        )

    def ban_user(
        self,
        user_id: int,
        *,
        reason: str,
        source_bot: str,
        sample_text: str = "",
        banned_by: int | None = None,
        now: float | None = None,
    ) -> bool:
        return self.state_store.ban_user(
            user_id,
            reason=reason,
            source_bot=source_bot,
            sample_text=sample_text,
            banned_by=banned_by,
            now=now,
        )

    def unban_user(
        self,
        user_id: int,
        *,
        unbanned_by: int | None = None,
        now: float | None = None,
    ) -> bool:
        return self.state_store.unban_user(
            user_id,
            static_blocked=self.cfg.blacklist.blocked_user_ids,
            unbanned_by=unbanned_by,
            now=now,
        )

    def get_ban_record(self, user_id: int) -> BanRecord | None:
        return self.state_store.get_ban_record(user_id)

    def list_banned_users(
        self, *, limit: int = 20, offset: int = 0
    ) -> tuple[list[BanRecord], int]:
        return self.state_store.list_banned_users(
            static_blocked=self.cfg.blacklist.blocked_user_ids,
            limit=limit,
            offset=offset,
        )

    def add_ad_word(
        self,
        word: str,
        *,
        source_bot: str,
        added_by: int | None = None,
        now: float | None = None,
    ) -> bool:
        return self.state_store.add_ad_word(
            word,
            source_bot=source_bot,
            added_by=added_by,
            static_words=self.cfg.ad_filter.contains_words,
            now=now,
        )

    def remove_ad_word(
        self,
        word: str,
        *,
        removed_by: int | None = None,
        now: float | None = None,
    ) -> bool:
        return self.state_store.remove_ad_word(
            word,
            removed_by=removed_by,
            static_words=self.cfg.ad_filter.contains_words,
            now=now,
        )

    def list_ad_words(self) -> tuple[str, ...]:
        return self.state_store.get_effective_contains_words(
            self.cfg.ad_filter.contains_words
        )

    def evaluate_stage(self, stage: FilterStage, ctx: FilterContext) -> FilterDecision:
        """Run all global rules belonging to the given stage in priority order."""
        for rule in self._rules:
            if rule.stage != stage:
                continue
            decision = rule.evaluate(ctx)
            if decision.matched:
                if decision.block_media_group and ctx.media_group_id is not None:
                    self.mark_media_group_blocked(
                        ctx.user_data, ctx.media_group_id, now=ctx.now
                    )
                if (
                    decision.rule_name == "ad_filter"
                    and self.cfg.ad_filter.auto_ban_on_match
                    and not ctx.is_admin
                ):
                    newly_banned = self.ban_user(
                        ctx.user_id,
                        reason=f"命中广告规则自动拉黑: {decision.reason}",
                        source_bot=ctx.bot_id,
                        sample_text=(ctx.text or ctx.caption)[:200],
                        now=ctx.now,
                    )
                    if newly_banned:
                        log.warning(
                            "Auto-banned user_id=%s globally across all bots (source_bot=%s, reason=%s)",
                            ctx.user_id,
                            ctx.bot_id,
                            decision.reason,
                        )
                log.info(
                    "Filtered message stage=%s rule=%s action=%s user_id=%s media_group=%s reason=%s",
                    stage.value,
                    decision.rule_name,
                    decision.action.value,
                    ctx.user_id,
                    ctx.media_group_id,
                    decision.reason,
                )
                return decision
        return FilterDecision.allow()

    def evaluate_pre_menu(self, ctx: FilterContext) -> FilterDecision:
        """Stage 1 (before business menus): blacklist, ad_filter, sensitive_word."""
        return self.evaluate_stage(FilterStage.PRE_MENU, ctx)

    def evaluate_pre_forward(self, ctx: FilterContext) -> FilterDecision:
        """Stage 3 (after business menus, before forwarding): spam, greeting, rate_limit."""
        return self.evaluate_stage(FilterStage.PRE_FORWARD, ctx)

    @staticmethod
    def mark_media_group_blocked(
        user_data: MutableMapping[str, Any],
        media_group_id: str | int,
        *,
        now: float | None = None,
        ttl_seconds: float = DEFAULT_BLOCKED_MEDIA_GROUP_TTL_SECONDS,
    ) -> None:
        current_ts = now if now is not None else time.time()
        str_gid = str(media_group_id)

        # Keep legacy set key in sync for Pickle compatibility
        blocked = user_data.setdefault("blocked_media_groups", set())
        blocked.add(str_gid)

        # Retain TTL map so delayed/out-of-order photos in the same album remain blocked
        ttl_map = user_data.setdefault("_blocked_media_groups_until", {})
        if isinstance(ttl_map, dict):
            expired = [k for k, exp in ttl_map.items() if exp <= current_ts]
            for k in expired:
                ttl_map.pop(k, None)
                blocked.discard(k)
            ttl_map[str_gid] = current_ts + ttl_seconds

    @staticmethod
    def is_media_group_blocked(
        user_data: MutableMapping[str, Any],
        media_group_id: str | int,
        *,
        consume: bool = False,
        now: float | None = None,
    ) -> bool:
        current_ts = now if now is not None else time.time()
        str_gid = str(media_group_id)

        ttl_map = user_data.get("_blocked_media_groups_until")
        if isinstance(ttl_map, dict) and str_gid in ttl_map:
            if ttl_map[str_gid] > current_ts:
                if consume:
                    # Keep TTL active for delayed late-arriving photos, only discard legacy set entry
                    blocked = user_data.get("blocked_media_groups")
                    if isinstance(blocked, set):
                        blocked.discard(str_gid)
                        blocked.discard(media_group_id)
                return True
            ttl_map.pop(str_gid, None)

        blocked = user_data.get("blocked_media_groups")
        if not isinstance(blocked, set):
            return False
        hit = str_gid in blocked or media_group_id in blocked
        if hit and consume:
            blocked.discard(str_gid)
            blocked.discard(media_group_id)
        return hit
