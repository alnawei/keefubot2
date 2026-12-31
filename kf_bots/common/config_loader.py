"""YAML + .env configuration loader with strict pre-startup validation."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from .config_schema import (
    VALID_AUTO_REPLY_MATCH_MODES,
    VALID_BLOCKABLE_MEDIA_TYPES,
    VALID_CAPTCHA_MODES,
    VALID_FILTER_ACTIONS,
    VALID_FILTER_SCOPES,
    AdFilterConfig,
    AppConfig,
    AutoReplyButton,
    AutoReplyRule,
    BlacklistConfig,
    BotInstanceConfig,
    CaptchaConfig,
    GlobalFiltersConfig,
    GreetingGuardConfig,
    LifecycleConfig,
    LoadedSystemConfig,
    LoggingConfig,
    MediaTypeFilterConfig,
    QueueConfig,
    RateLimitConfig,
    SensitiveWordConfig,
    SpamFilterConfig,
)

# Forbidden keys inside config/instances/*.yaml to enforce global unified filtering
FORBIDDEN_INSTANCE_FILTER_KEYS = frozenset(
    {
        "filters",
        "filter",
        "ad_filter",
        "sensitive_word",
        "spam_filter",
        "greeting_guard",
        "rate_limit",
        "blacklist",
        "captcha",
        "media_type_filter",
        "sticker_filter",
        "exact_words",
        "contains_words",
        "include_words",
        "regex_patterns",
        "message_interval",
        "disable_captcha",
    }
)

INSTANCE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class ConfigValidationError(ValueError):
    """Raised when configuration files fail structural or isolation validation."""


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigValidationError(f"配置文件不存在: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigValidationError(f"YAML 解析失败 ({path}): {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigValidationError(f"YAML 根节点必须为映射对象 ({path})")
    return raw


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Load key=value pairs from .env without mutating global os.environ."""
    if not env_path.exists():
        return {}

    try:
        from dotenv import dotenv_values  # type: ignore

        raw_values = dotenv_values(env_path)
        return {k: v for k, v in raw_values.items() if k and v is not None}
    except ImportError:
        pass

    parsed: dict[str, str] = {}
    for line_no, raw_line in enumerate(
        env_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigValidationError(
                f".env 格式错误 ({env_path}:{line_no}): 缺少 '='"
            )
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        parsed[key] = val
    return parsed


def _resolve_path(base_dir: Path, raw_path: str | Path) -> Path:
    p = Path(raw_path)
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def _require_bool(data: Mapping[str, Any], key: str, default: bool, ctx: str) -> bool:
    val = data.get(key, default)
    if not isinstance(val, bool):
        raise ConfigValidationError(f"{ctx}.{key} 必须为布尔值 (true/false)")
    return val


def _require_int(
    data: Mapping[str, Any],
    key: str,
    default: int | None,
    ctx: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if key not in data:
        if default is None:
            raise ConfigValidationError(f"{ctx}.{key} 为必填整数")
        val = default
    else:
        val = data[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigValidationError(f"{ctx}.{key} 必须为整数，当前值: {val!r}")
    if min_value is not None and val < min_value:
        raise ConfigValidationError(f"{ctx}.{key} 不能小于 {min_value}，当前值: {val}")
    if max_value is not None and val > max_value:
        raise ConfigValidationError(f"{ctx}.{key} 不能大于 {max_value}，当前值: {val}")
    return val


def _require_float(
    data: Mapping[str, Any],
    key: str,
    default: float,
    ctx: str,
    *,
    min_value: float | None = None,
) -> float:
    val = data.get(key, default)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigValidationError(f"{ctx}.{key} 必须为数字，当前值: {val!r}")
    fval = float(val)
    if min_value is not None and fval < min_value:
        raise ConfigValidationError(f"{ctx}.{key} 不能小于 {min_value}，当前值: {fval}")
    return fval


def _require_str(
    data: Mapping[str, Any],
    key: str,
    default: str | None,
    ctx: str,
    *,
    allow_empty: bool = False,
) -> str:
    if key not in data or data[key] is None:
        if default is None:
            raise ConfigValidationError(f"{ctx}.{key} 为必填字符串")
        val = default
    else:
        val = data[key]
    if not isinstance(val, str):
        raise ConfigValidationError(f"{ctx}.{key} 必须为字符串，当前值: {val!r}")
    if not allow_empty and not val.strip():
        raise ConfigValidationError(f"{ctx}.{key} 不能为空")
    return val


def _require_str_tuple(
    data: Mapping[str, Any], key: str, ctx: str, *, lowercase: bool = False
) -> tuple[str, ...]:
    raw = data.get(key, [])
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ConfigValidationError(f"{ctx}.{key} 必须为字符串列表")
    cleaned = []
    for item in raw:
        s = item.strip()
        if not s:
            continue
        cleaned.append(s.lower() if lowercase else s)
    return tuple(cleaned)


def _require_int_tuple(
    data: Mapping[str, Any],
    key: str,
    ctx: str,
    *,
    allow_empty: bool = True,
    positive_only: bool = False,
) -> tuple[int, ...]:
    raw = data.get(key, [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ConfigValidationError(f"{ctx}.{key} 必须为整数列表")
    result: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ConfigValidationError(f"{ctx}.{key} 包含非整数元素: {item!r}")
        if positive_only and item <= 0:
            raise ConfigValidationError(f"{ctx}.{key} 必须为正整数: {item}")
        result.append(item)
    if not allow_empty and not result:
        raise ConfigValidationError(f"{ctx}.{key} 不能为空")
    return tuple(result)


def _validate_scopes(data: Mapping[str, Any], default: Sequence[str], ctx: str) -> frozenset[str]:
    scopes = _require_str_tuple(data, "scopes", ctx, lowercase=True) or tuple(default)
    invalid = set(scopes) - VALID_FILTER_SCOPES
    if invalid:
        raise ConfigValidationError(
            f"{ctx}.scopes 包含非法作用域 {sorted(invalid)}，允许值: {sorted(VALID_FILTER_SCOPES)}"
        )
    return frozenset(scopes)


def _validate_action(data: Mapping[str, Any], default: str, ctx: str) -> str:
    action = _require_str(data, "action", default, ctx).strip().lower()
    if action not in VALID_FILTER_ACTIONS:
        raise ConfigValidationError(
            f"{ctx}.action 非法 ({action!r})，允许值: {sorted(VALID_FILTER_ACTIONS)}"
        )
    return action


def _compile_regexes(patterns: tuple[str, ...], ctx: str) -> tuple[re.Pattern[str], ...]:
    compiled = []
    for pat in patterns:
        try:
            compiled.append(re.compile(pat, re.IGNORECASE))
        except re.error as exc:
            raise ConfigValidationError(f"{ctx}.regex_patterns 正则语法错误 ({pat!r}): {exc}") from exc
    return tuple(compiled)


def _load_app_config(project_root: Path, app_yaml_path: Path) -> AppConfig:
    raw = _read_yaml_mapping(app_yaml_path)
    app_sec = raw.get("app") or {}
    log_sec = raw.get("logging") or {}
    queue_sec = raw.get("queue") or {}
    lc_sec = raw.get("lifecycle") or {}

    if not isinstance(app_sec, dict):
        raise ConfigValidationError("config/app.yaml: app 节点必须为映射对象")

    enabled_instances = _require_str_tuple(app_sec, "enabled_instances", "app")
    if not enabled_instances:
        raise ConfigValidationError("app.enabled_instances 不能为空，至少启用一个 Bot 实例")
    if len(set(enabled_instances)) != len(enabled_instances):
        raise ConfigValidationError("app.enabled_instances 包含重复的实例 ID")

    logging_cfg = LoggingConfig(
        level=_require_str(log_sec, "level", "INFO", "logging").upper(),
        log_dir=_resolve_path(project_root, _require_str(log_sec, "log_dir", "./logs", "logging")),
        file_name=_require_str(log_sec, "file_name", "keefufuboot.log", "logging"),
        backup_days=_require_int(log_sec, "backup_days", 14, "logging", min_value=1),
        console_enabled=_require_bool(log_sec, "console_enabled", True, "logging"),
    )

    queue_cfg = QueueConfig(
        poll_timeout=_require_int(queue_sec, "poll_timeout", 25, "queue", min_value=1, max_value=60),
        lease_seconds=_require_int(queue_sec, "lease_seconds", 300, "queue", min_value=10),
        idle_poll_seconds=_require_float(queue_sec, "idle_poll_seconds", 2.0, "queue", min_value=0.1),
        drain_timeout_seconds=_require_float(
            queue_sec, "drain_timeout_seconds", 15.0, "queue", min_value=1.0
        ),
    )

    lifecycle_cfg = LifecycleConfig(
        shutdown_timeout_seconds=_require_float(
            lc_sec, "shutdown_timeout_seconds", 25.0, "lifecycle", min_value=1.0
        ),
        max_consecutive_restarts=_require_int(
            lc_sec, "max_consecutive_restarts", 5, "lifecycle", min_value=0
        ),
        restart_base_delay_seconds=_require_float(
            lc_sec, "restart_base_delay_seconds", 3.0, "lifecycle", min_value=0.1
        ),
        restart_max_delay_seconds=_require_float(
            lc_sec, "restart_max_delay_seconds", 60.0, "lifecycle", min_value=0.5
        ),
    )

    return AppConfig(
        name=_require_str(app_sec, "name", "keefufuboot", "app"),
        data_root=_resolve_path(project_root, _require_str(app_sec, "data_root", "./data", "app")),
        lock_file=_resolve_path(
            project_root, _require_str(app_sec, "lock_file", "./data/.keefufuboot.lock", "app")
        ),
        env_file=_resolve_path(project_root, _require_str(app_sec, "env_file", "./.env", "app")),
        enabled_instances=enabled_instances,
        logging=logging_cfg,
        queue=queue_cfg,
        lifecycle=lifecycle_cfg,
    )


def _load_global_filters_config(
    project_root: Path, filters_yaml_path: Path, *, data_root: Path | None = None
) -> GlobalFiltersConfig:
    raw = _read_yaml_mapping(filters_yaml_path)

    bl_sec = raw.get("blacklist") or {}
    ad_sec = raw.get("ad_filter") or {}
    sw_sec = raw.get("sensitive_word") or {}
    sp_sec = raw.get("spam_filter") or {}
    gr_sec = raw.get("greeting_guard") or {}
    rl_sec = raw.get("rate_limit") or {}
    cp_sec = raw.get("captcha") or {}
    mt_sec = raw.get("media_type_filter") or {}

    ad_regex_raw = _require_str_tuple(ad_sec, "regex_patterns", "filters.ad_filter")
    sw_regex_raw = _require_str_tuple(sw_sec, "regex_patterns", "filters.sensitive_word")

    blocked_media_types = frozenset(
        _require_str_tuple(mt_sec, "blocked_types", "filters.media_type_filter", lowercase=True)
        or ("sticker", "animation", "dice")
    )
    invalid_media_types = blocked_media_types - VALID_BLOCKABLE_MEDIA_TYPES
    if invalid_media_types:
        raise ConfigValidationError(
            f"filters.media_type_filter.blocked_types 包含非法类型 {sorted(invalid_media_types)}，"
            f"允许值: {sorted(VALID_BLOCKABLE_MEDIA_TYPES)}"
        )

    captcha_mode = _require_str(cp_sec, "mode", "math", "filters.captcha").strip().lower()
    if captcha_mode not in VALID_CAPTCHA_MODES:
        raise ConfigValidationError(
            f"filters.captcha.mode 非法 ({captcha_mode!r})，允许值: {sorted(VALID_CAPTCHA_MODES)}"
        )

    raw_state_db = raw.get("state_db_path")
    if raw_state_db is not None:
        state_db_path = _resolve_path(
            project_root, _require_str(raw, "state_db_path", None, "filters")
        )
    elif data_root is not None:
        state_db_path = (data_root / "shared" / "global_filter_state.sqlite3").resolve()
    else:
        state_db_path = None

    return GlobalFiltersConfig(
        blacklist=BlacklistConfig(
            enabled=_require_bool(bl_sec, "enabled", True, "filters.blacklist"),
            blocked_user_ids=frozenset(
                _require_int_tuple(
                    bl_sec, "blocked_user_ids", "filters.blacklist", positive_only=True
                )
            ),
        ),
        ad_filter=AdFilterConfig(
            enabled=_require_bool(ad_sec, "enabled", True, "filters.ad_filter"),
            scopes=_validate_scopes(ad_sec, ("text", "caption"), "filters.ad_filter"),
            block_media_group=_require_bool(ad_sec, "block_media_group", True, "filters.ad_filter"),
            action=_validate_action(ad_sec, "silent_drop", "filters.ad_filter"),
            auto_ban_on_match=_require_bool(
                ad_sec, "auto_ban_on_match", True, "filters.ad_filter"
            ),
            exact_words=_require_str_tuple(
                ad_sec, "exact_words", "filters.ad_filter", lowercase=True
            ),
            contains_words=_require_str_tuple(
                ad_sec, "contains_words", "filters.ad_filter", lowercase=True
            ),
            regex_patterns=ad_regex_raw,
            compiled_regexes=_compile_regexes(ad_regex_raw, "filters.ad_filter"),
        ),
        sensitive_word=SensitiveWordConfig(
            enabled=_require_bool(sw_sec, "enabled", True, "filters.sensitive_word"),
            scopes=_validate_scopes(sw_sec, ("text", "caption"), "filters.sensitive_word"),
            block_media_group=_require_bool(
                sw_sec, "block_media_group", True, "filters.sensitive_word"
            ),
            action=_validate_action(sw_sec, "silent_drop", "filters.sensitive_word"),
            exact_words=_require_str_tuple(
                sw_sec, "exact_words", "filters.sensitive_word", lowercase=True
            ),
            contains_words=_require_str_tuple(
                sw_sec, "contains_words", "filters.sensitive_word", lowercase=True
            ),
            regex_patterns=sw_regex_raw,
            compiled_regexes=_compile_regexes(sw_regex_raw, "filters.sensitive_word"),
        ),
        spam_filter=SpamFilterConfig(
            enabled=_require_bool(sp_sec, "enabled", True, "filters.spam_filter"),
            block_media_group=_require_bool(
                sp_sec, "block_media_group", True, "filters.spam_filter"
            ),
            action=_validate_action(sp_sec, "silent_drop", "filters.spam_filter"),
            max_repeat_count=_require_int(
                sp_sec, "max_repeat_count", 3, "filters.spam_filter", min_value=0
            ),
            repeat_window_seconds=_require_int(
                sp_sec, "repeat_window_seconds", 60, "filters.spam_filter", min_value=1
            ),
            max_text_length=_require_int(
                sp_sec, "max_text_length", 0, "filters.spam_filter", min_value=0
            ),
        ),
        greeting_guard=GreetingGuardConfig(
            enabled=_require_bool(gr_sec, "enabled", True, "filters.greeting_guard"),
            scopes=_validate_scopes(gr_sec, ("text",), "filters.greeting_guard"),
            action=_validate_action(gr_sec, "reply_and_drop", "filters.greeting_guard"),
            exact_words=_require_str_tuple(
                gr_sec, "exact_words", "filters.greeting_guard", lowercase=True
            ),
            reply_html=_require_str(
                gr_sec,
                "reply_html",
                "🤖 <b>系统提示：</b>\n\n为了节约您的时间，请<b>直接详细说明您的问题</b>，或发送<b>订单截图</b>。",
                "filters.greeting_guard",
            ).strip(),
        ),
        rate_limit=RateLimitConfig(
            enabled=_require_bool(rl_sec, "enabled", True, "filters.rate_limit"),
            interval_seconds=_require_int(
                rl_sec, "interval_seconds", 5, "filters.rate_limit", min_value=0
            ),
            exempt_same_media_group=_require_bool(
                rl_sec, "exempt_same_media_group", True, "filters.rate_limit"
            ),
            reply_html=_require_str(
                rl_sec, "reply_html", "请不要频繁发送消息。", "filters.rate_limit"
            ).strip(),
        ),
        captcha=CaptchaConfig(
            enabled=_require_bool(cp_sec, "enabled", False, "filters.captcha"),
            mode=captcha_mode,
            max_attempts=_require_int(
                cp_sec, "max_attempts", 3, "filters.captcha", min_value=1
            ),
            mute_seconds=_require_int(
                cp_sec, "mute_seconds", 60, "filters.captcha", min_value=1
            ),
            auto_delete_seconds=_require_int(
                cp_sec, "auto_delete_seconds", 300, "filters.captcha", min_value=1
            ),
            prompt_ttl_seconds=_require_int(
                cp_sec, "prompt_ttl_seconds", 300, "filters.captcha", min_value=10
            ),
            hold_max_messages=_require_int(
                cp_sec, "hold_max_messages", 5, "filters.captcha", min_value=1, max_value=20
            ),
            hold_ttl_seconds=_require_int(
                cp_sec, "hold_ttl_seconds", 86400, "filters.captcha", min_value=60
            ),
            imgs_dir=_resolve_path(
                project_root, _require_str(cp_sec, "imgs_dir", "./assets/imgs", "filters.captcha")
            ),
        ),
        media_type_filter=MediaTypeFilterConfig(
            enabled=_require_bool(mt_sec, "enabled", True, "filters.media_type_filter"),
            blocked_types=blocked_media_types,
            action=_validate_action(mt_sec, "silent_drop", "filters.media_type_filter"),
            reply_html=_require_str(
                mt_sec,
                "reply_html",
                "🤖 客服暂不支持表情包/动图，请直接发送文字或图片截图说明问题。",
                "filters.media_type_filter",
                allow_empty=True,
            ).strip(),
        ),
        state_db_path=state_db_path,
    )


def _parse_auto_replies(raw: Mapping[str, Any], ctx: str) -> tuple[AutoReplyRule, ...]:
    items = raw.get("auto_replies")
    if items is None:
        return ()
    if not isinstance(items, list):
        raise ConfigValidationError(f"{ctx}.auto_replies 必须为规则列表")

    rules: list[AutoReplyRule] = []
    for idx, entry in enumerate(items):
        item_ctx = f"{ctx}.auto_replies[{idx}]"
        if not isinstance(entry, dict):
            raise ConfigValidationError(f"{item_ctx} 必须为映射对象")

        enabled = _require_bool(entry, "enabled", True, item_ctx)
        match = _require_str(entry, "match", "exact", item_ctx).strip().lower()
        if match not in VALID_AUTO_REPLY_MATCH_MODES:
            raise ConfigValidationError(
                f"{item_ctx}.match 非法 ({match!r})，允许值: {sorted(VALID_AUTO_REPLY_MATCH_MODES)}"
            )

        triggers = _require_str_tuple(entry, "triggers", item_ctx, lowercase=True)
        if not triggers:
            raise ConfigValidationError(f"{item_ctx}.triggers 不能为空，至少填写一个触发词")

        reply_html = _require_str(entry, "reply_html", None, item_ctx).strip()
        forward_to_admin = _require_bool(entry, "forward_to_admin", False, item_ctx)
        disable_preview = _require_bool(entry, "disable_web_page_preview", True, item_ctx)

        raw_buttons = entry.get("buttons") or []
        if not isinstance(raw_buttons, list):
            raise ConfigValidationError(f"{item_ctx}.buttons 必须为按钮列表")
        buttons: list[AutoReplyButton] = []
        for b_idx, btn in enumerate(raw_buttons):
            btn_ctx = f"{item_ctx}.buttons[{b_idx}]"
            if not isinstance(btn, dict):
                raise ConfigValidationError(f"{btn_ctx} 必须为包含 text 和 url 的映射对象")
            btn_text = _require_str(btn, "text", None, btn_ctx).strip()
            btn_url = _require_str(btn, "url", None, btn_ctx).strip()
            if not (btn_url.startswith("http://") or btn_url.startswith("https://") or btn_url.startswith("tg://")):
                raise ConfigValidationError(
                    f"{btn_ctx}.url 格式非法 ({btn_url!r})，必须以 http://、https:// 或 tg:// 开头"
                )
            buttons.append(AutoReplyButton(text=btn_text, url=btn_url))

        rules.append(
            AutoReplyRule(
                triggers=triggers,
                reply_html=reply_html,
                match=match,
                enabled=enabled,
                buttons=tuple(buttons),
                forward_to_admin=forward_to_admin,
                disable_web_page_preview=disable_preview,
            )
        )
    return tuple(rules)


def _load_instance_config(
    *,
    expected_id: str,
    instance_yaml_path: Path,
    data_root: Path,
    env_map: Mapping[str, str],
    checked_env_paths: Sequence[Path] = (),
) -> BotInstanceConfig:
    raw = _read_yaml_mapping(instance_yaml_path)
    ctx = f"instances/{expected_id}.yaml"

    # Enforce global-only filter rules: reject any per-bot filter keys
    forbidden_found = sorted(FORBIDDEN_INSTANCE_FILTER_KEYS.intersection(raw.keys()))
    if forbidden_found:
        raise ConfigValidationError(
            f"{ctx} 禁止配置过滤规则字段 {forbidden_found}；"
            "所有过滤规则必须统一在 config/common/filters.yaml 中管理"
        )

    # Enforce secrets live in .env rather than committed YAML
    if "bot_token" in raw or "token" in raw:
        raise ConfigValidationError(
            f"{ctx} 禁止明文写入 bot_token/token，请使用 token_env 指向 .env 中的环境变量"
        )

    bot_id = _require_str(raw, "id", None, ctx).strip()
    if not INSTANCE_ID_PATTERN.match(bot_id):
        raise ConfigValidationError(
            f"{ctx}.id 格式非法 ({bot_id!r})，仅允许小写字母开头及 a-z/0-9/_/-"
        )
    if bot_id != expected_id:
        raise ConfigValidationError(
            f"{ctx}.id ({bot_id!r}) 必须与文件名/启用列表 ID ({expected_id!r}) 一致"
        )

    plugin = _require_str(raw, "plugin", None, ctx).strip()
    app_name = _require_str(raw, "app_name", f"interactive-{bot_id}", ctx).strip()
    enabled = _require_bool(raw, "enabled", True, ctx)

    token_env = _require_str(raw, "token_env", None, ctx).strip()
    bot_token = env_map.get(token_env, "").strip()
    if enabled:
        if not bot_token:
            path_hints = ", ".join(
                f"{p} ({'存在' if p.exists() else '不存在'})" for p in checked_env_paths
            )
            raise ConfigValidationError(
                f"{ctx} 引用的环境变量 {token_env} 未设置或为空"
                f"（请在 .env 或系统环境变量中配置；已检查: {path_hints or '.env'}）"
            )
        if ":" not in bot_token or len(bot_token) < 10:
            raise ConfigValidationError(
                f"{ctx} 环境变量 {token_env} 对应的 Telegram Bot Token 格式异常"
            )

    admin_group_id = _require_int(raw, "admin_group_id", None, ctx)
    if admin_group_id >= 0:
        raise ConfigValidationError(
            f"{ctx}.admin_group_id 必须为负数群组 ID，当前值: {admin_group_id}"
        )

    admin_user_ids = _require_int_tuple(
        raw, "admin_user_ids", ctx, allow_empty=False, positive_only=True
    )

    support_contact = _require_str(raw, "support_contact", "@QS00008", ctx).strip()
    welcome_message = _require_str(raw, "welcome_message", "欢迎使用本机器人", ctx).strip()
    captcha_success_message = _require_str(
        raw, "captcha_success_message", "欢迎咨询，\n如有问题请一次说清。", ctx
    ).strip()

    delete_topic_as_forever_ban = _require_bool(
        raw, "delete_topic_as_forever_ban", False, ctx
    )
    delete_user_message_on_clear_cmd = _require_bool(
        raw, "delete_user_message_on_clear_cmd", True, ctx
    )

    custom_data_dir = raw.get("data_dir")
    if custom_data_dir is not None:
        if not isinstance(custom_data_dir, str) or not custom_data_dir.strip():
            raise ConfigValidationError(f"{ctx}.data_dir 必须为非空路径字符串")
        data_dir = _resolve_path(data_root.parent, custom_data_dir)
    else:
        data_dir = (data_root / bot_id).resolve()

    auto_replies = _parse_auto_replies(raw, ctx)

    return BotInstanceConfig(
        id=bot_id,
        app_name=app_name,
        plugin=plugin,
        enabled=enabled,
        token_env=token_env,
        bot_token=bot_token,
        admin_group_id=admin_group_id,
        admin_user_ids=admin_user_ids,
        support_contact=support_contact,
        welcome_message=welcome_message,
        captcha_success_message=captcha_success_message,
        delete_topic_as_forever_ban=delete_topic_as_forever_ban,
        delete_user_message_on_clear_cmd=delete_user_message_on_clear_cmd,
        data_dir=data_dir,
        auto_replies=auto_replies,
    )


def load_system_config(
    project_root: str | Path = ".",
    *,
    config_dir: str | Path | None = None,
    env_override: Mapping[str, str] | None = None,
    known_plugins: Sequence[str] | None = None,
) -> LoadedSystemConfig:
    """Load and strictly validate app, global filters, and all enabled bot instances."""
    root = Path(project_root).resolve()
    cfg_dir = Path(config_dir).resolve() if config_dir else (root / "config")

    app_cfg = _load_app_config(root, cfg_dir / "app.yaml")
    filters_cfg = _load_global_filters_config(
        root, cfg_dir / "common" / "filters.yaml", data_root=app_cfg.data_root
    )

    # Merge config/.env (fallback) + configured env_file (./.env) + process env + test override
    candidate_env_files: list[Path] = []
    config_dir_env = (cfg_dir / ".env").resolve()
    if config_dir_env != app_cfg.env_file:
        candidate_env_files.append(config_dir_env)
    candidate_env_files.append(app_cfg.env_file)

    merged_env: dict[str, str] = {}
    for env_path in candidate_env_files:
        merged_env.update(_parse_env_file(env_path))
    merged_env.update(os.environ)
    if env_override is not None:
        merged_env.update(env_override)

    instances: list[BotInstanceConfig] = []
    seen_tokens: dict[str, str] = {}
    seen_admin_groups: dict[int, str] = {}
    seen_data_dirs: dict[Path, str] = {}

    for inst_id in app_cfg.enabled_instances:
        inst_path = cfg_dir / "instances" / f"{inst_id}.yaml"
        inst_cfg = _load_instance_config(
            expected_id=inst_id,
            instance_yaml_path=inst_path,
            data_root=app_cfg.data_root,
            env_map=merged_env,
            checked_env_paths=candidate_env_files,
        )
        if not inst_cfg.enabled:
            continue

        if known_plugins is not None and inst_cfg.plugin not in known_plugins:
            raise ConfigValidationError(
                f"实例 {inst_cfg.id} 引用了未注册插件 {inst_cfg.plugin!r}，"
                f"可用插件: {sorted(known_plugins)}"
            )

        # Cross-instance isolation uniqueness checks
        if inst_cfg.bot_token in seen_tokens:
            other = seen_tokens[inst_cfg.bot_token]
            raise ConfigValidationError(
                f"检测到重复的 Bot Token：实例 {inst_cfg.id} 与 {other} 使用了同一个 Token，"
                "会导致 Telegram 409 Conflict 冲突"
            )
        seen_tokens[inst_cfg.bot_token] = inst_cfg.id

        if inst_cfg.admin_group_id in seen_admin_groups:
            other = seen_admin_groups[inst_cfg.admin_group_id]
            raise ConfigValidationError(
                f"检测到重复的 admin_group_id ({inst_cfg.admin_group_id})："
                f"实例 {inst_cfg.id} 与 {other} 不能共用同一个管理群，必须各自配置独立管理群"
            )
        seen_admin_groups[inst_cfg.admin_group_id] = inst_cfg.id

        if inst_cfg.data_dir in seen_data_dirs:
            other = seen_data_dirs[inst_cfg.data_dir]
            raise ConfigValidationError(
                f"检测到重复的 data_dir ({inst_cfg.data_dir})："
                f"实例 {inst_cfg.id} 与 {other} 必须使用独立数据目录"
            )
        seen_data_dirs[inst_cfg.data_dir] = inst_cfg.id

        instances.append(inst_cfg)

    if not instances:
        raise ConfigValidationError("没有处于 enabled=true 状态的 Bot 实例可供启动")

    return LoadedSystemConfig(
        project_root=root,
        app=app_cfg,
        global_filters=filters_cfg,
        instances=tuple(instances),
    )
