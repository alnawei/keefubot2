"""Immutable configuration schemas for the multi-bot framework."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Tuple


VALID_FILTER_SCOPES = frozenset({"text", "caption"})
VALID_FILTER_ACTIONS = frozenset({"silent_drop", "reply_and_drop"})
VALID_CAPTCHA_MODES = frozenset({"math", "image"})
VALID_BLOCKABLE_MEDIA_TYPES = frozenset(
    {"sticker", "animation", "dice", "video_note", "voice", "audio", "game", "poll"}
)
VALID_AUTO_REPLY_MATCH_MODES = frozenset({"exact", "contains"})


@dataclass(frozen=True)
class LoggingConfig:
    level: str = "INFO"
    log_dir: Path = Path("./logs")
    file_name: str = "keefufuboot.log"
    backup_days: int = 14
    console_enabled: bool = True


@dataclass(frozen=True)
class QueueConfig:
    poll_timeout: int = 25
    lease_seconds: int = 300
    idle_poll_seconds: float = 2.0
    drain_timeout_seconds: float = 15.0


@dataclass(frozen=True)
class LifecycleConfig:
    shutdown_timeout_seconds: float = 25.0
    max_consecutive_restarts: int = 5
    restart_base_delay_seconds: float = 3.0
    restart_max_delay_seconds: float = 60.0


@dataclass(frozen=True)
class AppConfig:
    name: str
    data_root: Path
    lock_file: Path
    env_file: Path
    enabled_instances: Tuple[str, ...]
    logging: LoggingConfig
    queue: QueueConfig
    lifecycle: LifecycleConfig


@dataclass(frozen=True)
class BlacklistConfig:
    enabled: bool = True
    blocked_user_ids: frozenset[int] = field(default_factory=frozenset)


@dataclass(frozen=True)
class AdFilterConfig:
    enabled: bool = True
    scopes: frozenset[str] = field(default_factory=lambda: frozenset({"text", "caption"}))
    block_media_group: bool = True
    action: str = "silent_drop"
    auto_ban_on_match: bool = False
    exact_words: Tuple[str, ...] = ()
    contains_words: Tuple[str, ...] = ()
    regex_patterns: Tuple[str, ...] = ()
    compiled_regexes: Tuple[re.Pattern[str], ...] = ()


@dataclass(frozen=True)
class SensitiveWordConfig:
    enabled: bool = True
    scopes: frozenset[str] = field(default_factory=lambda: frozenset({"text", "caption"}))
    block_media_group: bool = True
    action: str = "silent_drop"
    exact_words: Tuple[str, ...] = ()
    contains_words: Tuple[str, ...] = ()
    regex_patterns: Tuple[str, ...] = ()
    compiled_regexes: Tuple[re.Pattern[str], ...] = ()


@dataclass(frozen=True)
class SpamFilterConfig:
    enabled: bool = True
    block_media_group: bool = True
    action: str = "silent_drop"
    max_repeat_count: int = 3
    repeat_window_seconds: int = 60
    max_text_length: int = 0


@dataclass(frozen=True)
class GreetingGuardConfig:
    enabled: bool = True
    scopes: frozenset[str] = field(default_factory=lambda: frozenset({"text"}))
    action: str = "reply_and_drop"
    exact_words: Tuple[str, ...] = ()
    reply_html: str = ""


@dataclass(frozen=True)
class RateLimitConfig:
    enabled: bool = True
    interval_seconds: int = 5
    exempt_same_media_group: bool = True
    reply_html: str = "请不要频繁发送消息。"


@dataclass(frozen=True)
class CaptchaConfig:
    enabled: bool = False
    mode: str = "math"
    max_attempts: int = 3
    mute_seconds: int = 120
    auto_delete_seconds: int = 60
    prompt_ttl_seconds: int = 300
    hold_max_messages: int = 5
    hold_ttl_seconds: int = 86400
    imgs_dir: Path = Path("./assets/imgs")


@dataclass(frozen=True)
class MediaTypeFilterConfig:
    enabled: bool = True
    blocked_types: frozenset[str] = field(
        default_factory=lambda: frozenset({"sticker", "animation", "dice"})
    )
    action: str = "silent_drop"
    reply_html: str = "🤖 客服暂不支持表情包/动图，请直接发送文字或图片截图说明问题。"


@dataclass(frozen=True)
class GlobalFiltersConfig:
    """Single global filtering configuration shared identically by all bots."""

    blacklist: BlacklistConfig
    ad_filter: AdFilterConfig
    sensitive_word: SensitiveWordConfig
    spam_filter: SpamFilterConfig
    greeting_guard: GreetingGuardConfig
    rate_limit: RateLimitConfig
    captcha: CaptchaConfig
    media_type_filter: MediaTypeFilterConfig = field(
        default_factory=MediaTypeFilterConfig
    )
    state_db_path: Path | None = None


@dataclass(frozen=True)
class AutoReplyButton:
    text: str
    url: str


@dataclass(frozen=True)
class AutoReplyRule:
    triggers: Tuple[str, ...]
    reply_html: str
    match: str = "exact"
    enabled: bool = True
    buttons: Tuple[AutoReplyButton, ...] = ()
    forward_to_admin: bool = False
    disable_web_page_preview: bool = True


@dataclass(frozen=True)
class BotInstanceConfig:
    """Isolated runtime configuration for a single bot instance."""

    id: str
    app_name: str
    plugin: str
    enabled: bool
    token_env: str
    bot_token: str = field(repr=False)
    admin_group_id: int
    admin_user_ids: Tuple[int, ...]
    support_contact: str
    welcome_message: str
    captcha_success_message: str
    delete_topic_as_forever_ban: bool
    delete_user_message_on_clear_cmd: bool
    data_dir: Path
    auto_replies: Tuple[AutoReplyRule, ...] = ()

    @property
    def business_db_path(self) -> Path:
        return self.data_dir / "business.sqlite3"

    @property
    def durable_inbox_path(self) -> Path:
        return self.data_dir / "durable_inbox.sqlite3"

    @property
    def persistence_path(self) -> Path:
        return self.data_dir / "persistence.pickle"


@dataclass(frozen=True)
class LoadedSystemConfig:
    """Complete validated configuration tree ready for BotManager startup."""

    project_root: Path
    app: AppConfig
    global_filters: GlobalFiltersConfig
    instances: Tuple[BotInstanceConfig, ...]

    def get_instance(self, bot_id: str) -> BotInstanceConfig:
        for inst in self.instances:
            if inst.id == bot_id:
                return inst
        raise KeyError(f"Unknown bot instance id: {bot_id}")
