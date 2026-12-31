"""Data models for the unified global filtering pipeline."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, MutableMapping, Optional


class FilterAction(str, Enum):
    ALLOW = "allow"
    SILENT_DROP = "silent_drop"
    REPLY_AND_DROP = "reply_and_drop"
    CHALLENGE = "challenge"


class FilterStage(str, Enum):
    PRE_MENU = "pre_menu"
    PRE_FORWARD = "pre_forward"


@dataclass
class FilterContext:
    """Normalized per-message evaluation input (isolated per-bot user_data)."""

    bot_id: str
    user_id: int
    chat_id: int
    message_id: int
    text: str = ""
    caption: str = ""
    media_type: Optional[str] = None
    media_group_id: Optional[str] = None
    is_admin: bool = False
    user_data: MutableMapping[str, Any] = field(default_factory=dict)
    now: float = field(default_factory=time.time)

    @property
    def is_text_message(self) -> bool:
        return bool(self.text) and not bool(self.caption)

    @property
    def is_media_message(self) -> bool:
        return bool(self.caption) or self.media_group_id is not None or not bool(self.text)

    def content_for_scopes(self, scopes: Iterable[str]) -> list[tuple[str, str]]:
        """Return (scope_name, stripped_content) pairs applicable to the given scopes."""
        items: list[tuple[str, str]] = []
        scope_set = set(scopes)
        if "text" in scope_set and self.text:
            stripped = self.text.strip()
            if stripped:
                items.append(("text", stripped))
        if "caption" in scope_set and self.caption:
            stripped = self.caption.strip()
            if stripped:
                items.append(("caption", stripped))
        return items


@dataclass(frozen=True)
class FilterDecision:
    """Outcome returned by a filter rule or pipeline stage."""

    matched: bool
    rule_name: str
    action: FilterAction = FilterAction.ALLOW
    reason: str = ""
    reply_html: Optional[str] = None
    block_media_group: bool = False

    @classmethod
    def allow(cls, rule_name: str = "pipeline") -> "FilterDecision":
        return cls(matched=False, rule_name=rule_name, action=FilterAction.ALLOW)
