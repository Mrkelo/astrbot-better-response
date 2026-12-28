"""Global and per-group dynamic configuration management."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .time_window import parse_time_ranges

DEFAULT_DIRECT_NOREPLY_PROMPT = (
    "你正在参与 QQ 群聊。你可以直接正常回复；如果你判断当前无需回复"
    "（例如对话已自然结束、对方只是客套、话题与你无关、或群内其他 Bot 正在循环礼貌寒暄），"
    "请只输出 <NOREPLY>（不要输出任何其他文字），系统将保持沉默不向群里发送任何消息。"
)

DEFAULT_SKIP_REPLY_TOOL_PROMPT = (
    "你已配备 `skip_reply` 工具：当你判断当前群聊消息无需回复"
    "（例如对话已自然结束、对方仅礼貌客套、不想接话、或群内其他 Bot 正在互相寒暄）时，"
    "请主动调用 `skip_reply(reason=...)` 工具声明跳过本轮回复；"
    "调用后系统将彻底拦截本次输出，不会向群聊发送任何消息。"
)

DEFAULT_PATROL_CUSTOM_PROMPT = (
    "你正在定期查看 QQ 群聊的未读缓存记录。请先调用 read_group_messages 查看群内最新聊天内容，"
    "判断当前是否需要你主动插话或回应。\n"
    "准则：\n"
    "1. 只有在话题有趣、有人求助、或自然适合你参与时才调用 send_group_message 发言；\n"
    "2. 严禁为了刷存在感强行接话；若群里在闲聊与你无关的话题、对话已自然结束、或有其他 Bot 正在互相客套，"
    "请调用 skip_reply 保持沉默；\n"
    "3. 你的普通文本输出不会发给群友，只有调用 send_group_message 才会真正发送消息。"
)

DEFAULT_SHARED_PATROL_PROMPT = (
    "[群聊巡检审核] 以下是本群最近新增的未读群聊记录，请你结合上下文判断当前是否需要主动插话发言：\n"
    "- 如果话题有趣、有人求助或自然适合你参与，请直接像平时一样回复群友；\n"
    "- 如果只是无关闲聊、对话已自然结束、或群内其他 Bot 正在互相客套，无需发言，"
    "请调用 skip_reply 工具（或只输出 <NOREPLY>）保持沉默。"
)

VALID_PROMPT_MODES = ("reuse_persona", "custom", "hybrid")
VALID_NOREPLY_MODES = ("contains", "strict")
VALID_PATROL_SESSION_MODES = ("shared_main_session", "isolated_provider")
VALID_PATROL_IMAGE_MODES = ("on_demand", "always", "off")


def _parse_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on", "y", "开启", "开"):
            return True
        if lowered in ("false", "0", "no", "off", "n", "关闭", "关"):
            return False
    raise ValueError(f"字段 {field_name} 需要布尔值 (true/false)，收到: {value!r}")


def _parse_int(value: Any, field_name: str, *, min_value: int, max_value: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"字段 {field_name} 需要整数，收到布尔值: {value!r}")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"字段 {field_name} 需要整数，收到: {value!r}") from exc
    if parsed < min_value:
        raise ValueError(f"字段 {field_name} 不能小于 {min_value}，收到: {parsed}")
    if max_value is not None and parsed > max_value:
        raise ValueError(f"字段 {field_name} 不能大于 {max_value}，收到: {parsed}")
    return parsed


def _parse_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        return [part.strip() for part in text.replace("，", ",").split(",") if part.strip()]
    raise ValueError(f"字段 {field_name} 需要字符串列表，收到: {value!r}")


def _parse_enum(value: Any, field_name: str, allowed: tuple[str, ...]) -> str:
    text = str(value).strip()
    if text not in allowed:
        raise ValueError(f"字段 {field_name} 仅支持 {allowed}，收到: {value!r}")
    return text


def _parse_str(value: Any, _field_name: str) -> str:
    return "" if value is None else str(value).strip()


def _parse_time_range_list(value: Any, field_name: str) -> list[str]:
    items = _parse_str_list(value, field_name)
    if not items:
        return []
    return [rng.raw for rng in parse_time_ranges(items)]


def _parse_patrol_interval(value: Any, field_name: str = "patrol_interval_seconds") -> int:
    parsed = _parse_int(value, field_name, min_value=0, max_value=86400)
    if 0 < parsed < 10:
        raise ValueError(f"字段 {field_name} 仅支持 0（关闭定时巡检）或 10~86400 秒，收到: {parsed}")
    return parsed


def _parse_patrol_image_mode(value: Any, field_name: str = "patrol_image_mode") -> str:
    if isinstance(value, bool):
        return "always" if value else "off"
    text = str(value).strip().lower()
    if text in VALID_PATROL_IMAGE_MODES:
        return text
    if text in ("true", "1", "yes", "on", "开启", "开"):
        return "always"
    if text in ("false", "0", "no", "关闭", "关"):
        return "off"
    raise ValueError(f"字段 {field_name} 仅支持 {VALID_PATROL_IMAGE_MODES}，收到: {value!r}")


# Field spec for per-group overrides: field_name -> validator(value) -> typed value
GROUP_OVERRIDE_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "enabled": lambda v: _parse_bool(v, "enabled"),
    "enable_skip_reply_tool": lambda v: _parse_bool(v, "enable_skip_reply_tool"),
    "patrol_enabled": lambda v: _parse_bool(v, "patrol_enabled"),
    "patrol_session_mode": lambda v: _parse_enum(v, "patrol_session_mode", VALID_PATROL_SESSION_MODES),
    "shared_patrol_prompt": lambda v: "" if v is None else str(v),
    "patrol_interval_seconds": lambda v: _parse_patrol_interval(v, "patrol_interval_seconds"),
    "patrol_jitter_seconds": lambda v: _parse_int(v, "patrol_jitter_seconds", min_value=0, max_value=3600),
    "patrol_unread_threshold": lambda v: _parse_int(v, "patrol_unread_threshold", min_value=0, max_value=500),
    "patrol_image_mode": lambda v: _parse_patrol_image_mode(v, "patrol_image_mode"),
    "patrol_max_images": lambda v: _parse_int(v, "patrol_max_images", min_value=0, max_value=20),
    "patrol_active_hours": lambda v: _parse_time_range_list(v, "patrol_active_hours"),
    "quiet_hours_enabled": lambda v: _parse_bool(v, "quiet_hours_enabled"),
    "quiet_hours": lambda v: _parse_time_range_list(v, "quiet_hours"),
    "quiet_hours_timezone": lambda v: _parse_str(v, "quiet_hours_timezone"),
    "patrol_provider_id": lambda v: _parse_str(v, "patrol_provider_id"),
    "patrol_prompt_mode": lambda v: _parse_enum(v, "patrol_prompt_mode", VALID_PROMPT_MODES),
    "patrol_persona_id": lambda v: _parse_str(v, "patrol_persona_id"),
    "patrol_custom_prompt": lambda v: "" if v is None else str(v),
    "patrol_max_steps": lambda v: _parse_int(v, "patrol_max_steps", min_value=1, max_value=32),
    "patrol_include_conversation_context": lambda v: _parse_bool(v, "patrol_include_conversation_context"),
    "patrol_conversation_turns": lambda v: _parse_int(v, "patrol_conversation_turns", min_value=1, max_value=50),
    "sync_patrol_to_conversation": lambda v: _parse_bool(v, "sync_patrol_to_conversation"),
    "reuse_active_llm_tools": lambda v: _parse_bool(v, "reuse_active_llm_tools"),
    "default_read_limit": lambda v: _parse_int(v, "default_read_limit", min_value=1, max_value=500),
    "max_read_limit": lambda v: _parse_int(v, "max_read_limit", min_value=1, max_value=1000),
    "max_read_chars": lambda v: _parse_int(v, "max_read_chars", min_value=500, max_value=200000),
    "enable_image_caption": lambda v: _parse_bool(v, "enable_image_caption"),
    "other_bot_ids": lambda v: _parse_str_list(v, "other_bot_ids"),
    "enable_bot_loop_limit": lambda v: _parse_bool(v, "enable_bot_loop_limit"),
    "max_consecutive_bot_turns": lambda v: _parse_int(v, "max_consecutive_bot_turns", min_value=0, max_value=100),
    "min_reply_interval_seconds": lambda v: _parse_int(v, "min_reply_interval_seconds", min_value=0, max_value=86400),
    "max_sends_per_turn": lambda v: _parse_int(v, "max_sends_per_turn", min_value=1, max_value=10),
}


@dataclass(slots=True)
class GlobalPluginConfig:
    """Flattened global defaults parsed from AstrBot plugin config."""

    # routing
    enabled: bool = True
    group_whitelist: list[str] = field(default_factory=list)
    group_blacklist: list[str] = field(default_factory=list)
    pass_through_commands: bool = True

    # noreply
    noreply_token: str = "<NOREPLY>"
    noreply_match_mode: str = "contains"
    inject_noreply_prompt: bool = True
    direct_noreply_prompt: str = DEFAULT_DIRECT_NOREPLY_PROMPT
    enable_skip_reply_tool: bool = True
    skip_reply_tool_prompt: str = DEFAULT_SKIP_REPLY_TOOL_PROMPT

    # cache
    cache_dir: str = ""
    cache_retention_days: int = 7
    image_cache_max_mb: int = 50
    default_read_limit: int = 30
    max_read_limit: int = 100
    max_read_chars: int = 12000
    enable_image_caption: bool = False

    # patrol
    patrol_enabled: bool = True
    patrol_session_mode: str = "shared_main_session"
    shared_patrol_prompt: str = DEFAULT_SHARED_PATROL_PROMPT
    patrol_interval_seconds: int = 60
    patrol_jitter_seconds: int = 10
    patrol_unread_threshold: int = 0
    patrol_image_mode: str = "on_demand"
    patrol_max_images: int = 4
    patrol_active_hours: list[str] = field(default_factory=list)
    quiet_hours_enabled: bool = False
    quiet_hours: list[str] = field(default_factory=lambda: ["00:00-08:00"])
    quiet_hours_timezone: str = ""
    patrol_provider_id: str = ""
    patrol_prompt_mode: str = "reuse_persona"
    patrol_persona_id: str = ""
    patrol_custom_prompt: str = DEFAULT_PATROL_CUSTOM_PROMPT
    patrol_max_steps: int = 6
    patrol_include_conversation_context: bool = False
    patrol_conversation_turns: int = 6
    sync_patrol_to_conversation: bool = True
    reuse_active_llm_tools: bool = False

    # guard
    other_bot_ids: list[str] = field(default_factory=list)
    enable_bot_loop_limit: bool = False
    max_consecutive_bot_turns: int = 3
    min_reply_interval_seconds: int = 20
    max_sends_per_turn: int = 2

    # debug
    debug_mode: bool = False
    debug_log_dir: str = ""
    debug_log_retention_days: int = 7
    debug_log_max_mb: int = 20
    debug_log_prompt_payload: bool = True

    # static WebUI overrides
    group_overrides_json: str = "{}"


@dataclass(slots=True)
class EffectiveGroupConfig:
    """Resolved per-group configuration after merging global + WebUI + runtime overrides."""

    group_id: str
    enabled: bool
    enable_skip_reply_tool: bool
    patrol_enabled: bool
    patrol_session_mode: str
    shared_patrol_prompt: str
    patrol_interval_seconds: int
    patrol_jitter_seconds: int
    patrol_unread_threshold: int
    patrol_image_mode: str
    patrol_max_images: int
    patrol_active_hours: list[str]
    quiet_hours_enabled: bool
    quiet_hours: list[str]
    quiet_hours_timezone: str
    patrol_provider_id: str
    patrol_prompt_mode: str
    patrol_persona_id: str
    patrol_custom_prompt: str
    patrol_max_steps: int
    patrol_include_conversation_context: bool
    patrol_conversation_turns: int
    sync_patrol_to_conversation: bool
    reuse_active_llm_tools: bool
    default_read_limit: int
    max_read_limit: int
    max_read_chars: int
    enable_image_caption: bool
    other_bot_ids: list[str]
    enable_bot_loop_limit: bool
    max_consecutive_bot_turns: int
    min_reply_interval_seconds: int
    max_sends_per_turn: int
    override_sources: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _lookup_nested(raw: dict[str, Any], section: str, key: str, default: Any) -> Any:
    """Read key from grouped section first, falling back to top-level flat key."""
    sec = raw.get(section)
    if isinstance(sec, dict) and key in sec:
        return sec[key]
    if key in raw:
        return raw[key]
    return default


def parse_global_config(raw: dict[str, Any] | None) -> GlobalPluginConfig:
    """Parse grouped or flat AstrBot config dict into a validated GlobalPluginConfig."""
    data = dict(raw or {})
    cfg = GlobalPluginConfig()

    cfg.enabled = _parse_bool(_lookup_nested(data, "routing", "enabled", cfg.enabled), "enabled")
    cfg.group_whitelist = _parse_str_list(
        _lookup_nested(data, "routing", "group_whitelist", cfg.group_whitelist), "group_whitelist"
    )
    cfg.group_blacklist = _parse_str_list(
        _lookup_nested(data, "routing", "group_blacklist", cfg.group_blacklist), "group_blacklist"
    )
    cfg.pass_through_commands = _parse_bool(
        _lookup_nested(data, "routing", "pass_through_commands", cfg.pass_through_commands),
        "pass_through_commands",
    )

    cfg.noreply_token = (
        _parse_str(_lookup_nested(data, "noreply", "noreply_token", cfg.noreply_token), "noreply_token")
        or "<NOREPLY>"
    )
    cfg.noreply_match_mode = _parse_enum(
        _lookup_nested(data, "noreply", "noreply_match_mode", cfg.noreply_match_mode),
        "noreply_match_mode",
        VALID_NOREPLY_MODES,
    )
    cfg.inject_noreply_prompt = _parse_bool(
        _lookup_nested(data, "noreply", "inject_noreply_prompt", cfg.inject_noreply_prompt),
        "inject_noreply_prompt",
    )
    raw_direct = _lookup_nested(data, "noreply", "direct_noreply_prompt", cfg.direct_noreply_prompt)
    cfg.direct_noreply_prompt = str(raw_direct) if raw_direct is not None else DEFAULT_DIRECT_NOREPLY_PROMPT
    cfg.enable_skip_reply_tool = _parse_bool(
        _lookup_nested(data, "noreply", "enable_skip_reply_tool", cfg.enable_skip_reply_tool),
        "enable_skip_reply_tool",
    )
    raw_skip_tool_prompt = _lookup_nested(
        data, "noreply", "skip_reply_tool_prompt", cfg.skip_reply_tool_prompt
    )
    cfg.skip_reply_tool_prompt = (
        str(raw_skip_tool_prompt)
        if raw_skip_tool_prompt is not None
        else DEFAULT_SKIP_REPLY_TOOL_PROMPT
    )

    cfg.cache_dir = _parse_str(_lookup_nested(data, "cache", "cache_dir", cfg.cache_dir), "cache_dir")
    cfg.cache_retention_days = _parse_int(
        _lookup_nested(data, "cache", "cache_retention_days", cfg.cache_retention_days),
        "cache_retention_days",
        min_value=1,
        max_value=365,
    )
    cfg.image_cache_max_mb = _parse_int(
        _lookup_nested(data, "cache", "image_cache_max_mb", cfg.image_cache_max_mb),
        "image_cache_max_mb",
        min_value=0,
        max_value=10240,
    )
    cfg.default_read_limit = _parse_int(
        _lookup_nested(data, "cache", "default_read_limit", cfg.default_read_limit),
        "default_read_limit",
        min_value=1,
        max_value=500,
    )
    cfg.max_read_limit = _parse_int(
        _lookup_nested(data, "cache", "max_read_limit", cfg.max_read_limit),
        "max_read_limit",
        min_value=1,
        max_value=1000,
    )
    if cfg.default_read_limit > cfg.max_read_limit:
        cfg.default_read_limit = cfg.max_read_limit
    cfg.max_read_chars = _parse_int(
        _lookup_nested(data, "cache", "max_read_chars", cfg.max_read_chars),
        "max_read_chars",
        min_value=500,
        max_value=200000,
    )
    cfg.enable_image_caption = _parse_bool(
        _lookup_nested(data, "cache", "enable_image_caption", cfg.enable_image_caption),
        "enable_image_caption",
    )

    cfg.patrol_enabled = _parse_bool(
        _lookup_nested(data, "patrol", "patrol_enabled", cfg.patrol_enabled), "patrol_enabled"
    )
    cfg.patrol_session_mode = _parse_enum(
        _lookup_nested(data, "patrol", "patrol_session_mode", cfg.patrol_session_mode),
        "patrol_session_mode",
        VALID_PATROL_SESSION_MODES,
    )
    raw_shared_prompt = _lookup_nested(data, "patrol", "shared_patrol_prompt", cfg.shared_patrol_prompt)
    cfg.shared_patrol_prompt = (
        str(raw_shared_prompt) if raw_shared_prompt is not None else DEFAULT_SHARED_PATROL_PROMPT
    )
    cfg.patrol_interval_seconds = _parse_patrol_interval(
        _lookup_nested(data, "patrol", "patrol_interval_seconds", cfg.patrol_interval_seconds),
        "patrol_interval_seconds",
    )
    cfg.patrol_jitter_seconds = _parse_int(
        _lookup_nested(data, "patrol", "patrol_jitter_seconds", cfg.patrol_jitter_seconds),
        "patrol_jitter_seconds",
        min_value=0,
        max_value=3600,
    )
    cfg.patrol_unread_threshold = _parse_int(
        _lookup_nested(data, "patrol", "patrol_unread_threshold", cfg.patrol_unread_threshold),
        "patrol_unread_threshold",
        min_value=0,
        max_value=500,
    )
    _sentinel = object()
    raw_img_mode = _lookup_nested(data, "patrol", "patrol_image_mode", _sentinel)
    if raw_img_mode is not _sentinel:
        cfg.patrol_image_mode = _parse_patrol_image_mode(raw_img_mode, "patrol_image_mode")
    else:
        raw_legacy_pass = _lookup_nested(data, "patrol", "patrol_pass_images", _sentinel)
        if raw_legacy_pass is not _sentinel:
            cfg.patrol_image_mode = _parse_patrol_image_mode(
                _parse_bool(raw_legacy_pass, "patrol_pass_images"), "patrol_image_mode"
            )
    cfg.patrol_max_images = _parse_int(
        _lookup_nested(data, "patrol", "patrol_max_images", cfg.patrol_max_images),
        "patrol_max_images",
        min_value=0,
        max_value=20,
    )
    cfg.patrol_active_hours = _parse_time_range_list(
        _lookup_nested(data, "patrol", "patrol_active_hours", cfg.patrol_active_hours),
        "patrol_active_hours",
    )
    cfg.quiet_hours_enabled = _parse_bool(
        _lookup_nested(data, "patrol", "quiet_hours_enabled", cfg.quiet_hours_enabled),
        "quiet_hours_enabled",
    )
    cfg.quiet_hours = _parse_time_range_list(
        _lookup_nested(data, "patrol", "quiet_hours", cfg.quiet_hours),
        "quiet_hours",
    )
    cfg.quiet_hours_timezone = _parse_str(
        _lookup_nested(data, "patrol", "quiet_hours_timezone", cfg.quiet_hours_timezone),
        "quiet_hours_timezone",
    )
    cfg.patrol_provider_id = _parse_str(
        _lookup_nested(data, "patrol", "patrol_provider_id", cfg.patrol_provider_id),
        "patrol_provider_id",
    )
    cfg.patrol_prompt_mode = _parse_enum(
        _lookup_nested(data, "patrol", "patrol_prompt_mode", cfg.patrol_prompt_mode),
        "patrol_prompt_mode",
        VALID_PROMPT_MODES,
    )
    cfg.patrol_persona_id = _parse_str(
        _lookup_nested(data, "patrol", "patrol_persona_id", cfg.patrol_persona_id),
        "patrol_persona_id",
    )
    raw_patrol_prompt = _lookup_nested(data, "patrol", "patrol_custom_prompt", cfg.patrol_custom_prompt)
    cfg.patrol_custom_prompt = (
        str(raw_patrol_prompt) if raw_patrol_prompt is not None else DEFAULT_PATROL_CUSTOM_PROMPT
    )
    cfg.patrol_max_steps = _parse_int(
        _lookup_nested(data, "patrol", "patrol_max_steps", cfg.patrol_max_steps),
        "patrol_max_steps",
        min_value=1,
        max_value=32,
    )
    cfg.patrol_include_conversation_context = _parse_bool(
        _lookup_nested(
            data,
            "patrol",
            "patrol_include_conversation_context",
            cfg.patrol_include_conversation_context,
        ),
        "patrol_include_conversation_context",
    )
    cfg.patrol_conversation_turns = _parse_int(
        _lookup_nested(data, "patrol", "patrol_conversation_turns", cfg.patrol_conversation_turns),
        "patrol_conversation_turns",
        min_value=1,
        max_value=50,
    )
    cfg.sync_patrol_to_conversation = _parse_bool(
        _lookup_nested(data, "patrol", "sync_patrol_to_conversation", cfg.sync_patrol_to_conversation),
        "sync_patrol_to_conversation",
    )
    cfg.reuse_active_llm_tools = _parse_bool(
        _lookup_nested(data, "patrol", "reuse_active_llm_tools", cfg.reuse_active_llm_tools),
        "reuse_active_llm_tools",
    )

    cfg.other_bot_ids = _parse_str_list(
        _lookup_nested(data, "guard", "other_bot_ids", cfg.other_bot_ids), "other_bot_ids"
    )
    cfg.enable_bot_loop_limit = _parse_bool(
        _lookup_nested(data, "guard", "enable_bot_loop_limit", cfg.enable_bot_loop_limit),
        "enable_bot_loop_limit",
    )
    cfg.max_consecutive_bot_turns = _parse_int(
        _lookup_nested(data, "guard", "max_consecutive_bot_turns", cfg.max_consecutive_bot_turns),
        "max_consecutive_bot_turns",
        min_value=0,
        max_value=100,
    )
    cfg.min_reply_interval_seconds = _parse_int(
        _lookup_nested(data, "guard", "min_reply_interval_seconds", cfg.min_reply_interval_seconds),
        "min_reply_interval_seconds",
        min_value=0,
        max_value=86400,
    )
    cfg.max_sends_per_turn = _parse_int(
        _lookup_nested(data, "guard", "max_sends_per_turn", cfg.max_sends_per_turn),
        "max_sends_per_turn",
        min_value=1,
        max_value=10,
    )

    cfg.debug_mode = _parse_bool(
        _lookup_nested(data, "debug", "debug_mode", cfg.debug_mode), "debug_mode"
    )
    cfg.debug_log_dir = _parse_str(
        _lookup_nested(data, "debug", "debug_log_dir", cfg.debug_log_dir), "debug_log_dir"
    )
    cfg.debug_log_retention_days = _parse_int(
        _lookup_nested(data, "debug", "debug_log_retention_days", cfg.debug_log_retention_days),
        "debug_log_retention_days",
        min_value=1,
        max_value=365,
    )
    cfg.debug_log_max_mb = _parse_int(
        _lookup_nested(data, "debug", "debug_log_max_mb", cfg.debug_log_max_mb),
        "debug_log_max_mb",
        min_value=1,
        max_value=500,
    )
    cfg.debug_log_prompt_payload = _parse_bool(
        _lookup_nested(data, "debug", "debug_log_prompt_payload", cfg.debug_log_prompt_payload),
        "debug_log_prompt_payload",
    )

    raw_overrides = data.get("group_overrides_json", "{}")
    cfg.group_overrides_json = (
        json.dumps(raw_overrides, ensure_ascii=False)
        if isinstance(raw_overrides, dict)
        else str(raw_overrides or "{}")
    )
    return cfg


class GroupConfigManager:
    """Manages 3-layer config merging: global < WebUI JSON overrides < runtime dynamic overrides."""

    def __init__(
        self,
        raw_config: dict[str, Any] | None,
        data_dir: Path,
        *,
        on_group_changed: Callable[[str], None] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._overrides_path = self._data_dir / "group_overrides.json"
        self._on_group_changed = on_group_changed
        self.global_config = parse_global_config(raw_config)
        self._webui_overrides = self._parse_webui_overrides(self.global_config.group_overrides_json)
        self._runtime_overrides = self._load_runtime_overrides()

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def overrides_path(self) -> Path:
        return self._overrides_path

    def _resolve_subdir_within_data_dir(self, raw_path: str, default_subdir: str) -> Path:
        """Restrict persistent storage paths strictly under the plugin data directory."""
        base_dir = self._data_dir.resolve()
        default_dir = (base_dir / default_subdir).resolve()
        text = (raw_path or "").strip()
        if not text:
            return default_dir

        raw = Path(text).expanduser()
        candidate = (base_dir / raw).resolve() if not raw.is_absolute() else raw.resolve()
        if candidate.is_relative_to(base_dir):
            return candidate

        from astrbot.api import logger

        logger.warning(
            f"[BetterResponse] 配置路径 {text!r} 超出插件数据目录 {base_dir}，"
            f"已自动回退到默认目录 {default_dir}"
        )
        return default_dir

    def resolve_cache_dir(self) -> Path:
        return self._resolve_subdir_within_data_dir(
            self.global_config.cache_dir, "group_cache"
        )

    def resolve_debug_log_dir(self) -> Path:
        return self._resolve_subdir_within_data_dir(
            self.global_config.debug_log_dir, "logs"
        )

    def is_group_allowed(self, group_id: str) -> bool:
        gid = str(group_id).strip()
        if not gid:
            return False
        if not self.global_config.enabled:
            return False
        if gid in self.global_config.group_blacklist:
            return False
        if self.global_config.group_whitelist and gid not in self.global_config.group_whitelist:
            return False
        return self.get_group_config(gid).enabled

    def _parse_webui_overrides(self, raw_json: str) -> dict[str, dict[str, Any]]:
        text = (raw_json or "").strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        cleaned: dict[str, dict[str, Any]] = {}
        for gid, fields in parsed.items():
            if not isinstance(fields, dict):
                continue
            valid_fields: dict[str, Any] = {}
            for k, v in fields.items():
                norm_k = "patrol_image_mode" if k == "patrol_pass_images" else k
                if norm_k == "patrol_image_mode" and k == "patrol_pass_images" and "patrol_image_mode" in fields:
                    continue
                validator = GROUP_OVERRIDE_VALIDATORS.get(norm_k)
                if validator is None:
                    continue
                try:
                    valid_fields[norm_k] = validator(v)
                except ValueError:
                    continue
            if valid_fields:
                cleaned[str(gid).strip()] = valid_fields
        return cleaned

    def _load_runtime_overrides(self) -> dict[str, dict[str, Any]]:
        if not self._overrides_path.exists():
            return {}
        try:
            with self._overrides_path.open("r", encoding="utf-8") as fh:
                parsed = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(parsed, dict):
            return {}
        cleaned: dict[str, dict[str, Any]] = {}
        for gid, fields in parsed.items():
            if not isinstance(fields, dict):
                continue
            valid_fields: dict[str, Any] = {}
            for k, v in fields.items():
                norm_k = "patrol_image_mode" if k == "patrol_pass_images" else k
                if norm_k == "patrol_image_mode" and k == "patrol_pass_images" and "patrol_image_mode" in fields:
                    continue
                validator = GROUP_OVERRIDE_VALIDATORS.get(norm_k)
                if validator is None:
                    continue
                try:
                    valid_fields[norm_k] = validator(v)
                except ValueError:
                    continue
            if valid_fields:
                cleaned[str(gid).strip()] = valid_fields
        return cleaned

    def _save_runtime_overrides(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self._overrides_path.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(self._runtime_overrides, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp_path, self._overrides_path)

    def get_group_config(self, group_id: str) -> EffectiveGroupConfig:
        gid = str(group_id).strip()
        g = self.global_config
        merged: dict[str, Any] = {
            "enabled": g.enabled,
            "enable_skip_reply_tool": g.enable_skip_reply_tool,
            "patrol_enabled": g.patrol_enabled,
            "patrol_session_mode": g.patrol_session_mode,
            "shared_patrol_prompt": g.shared_patrol_prompt,
            "patrol_interval_seconds": g.patrol_interval_seconds,
            "patrol_jitter_seconds": g.patrol_jitter_seconds,
            "patrol_unread_threshold": g.patrol_unread_threshold,
            "patrol_image_mode": g.patrol_image_mode,
            "patrol_max_images": g.patrol_max_images,
            "patrol_active_hours": list(g.patrol_active_hours),
            "quiet_hours_enabled": g.quiet_hours_enabled,
            "quiet_hours": list(g.quiet_hours),
            "quiet_hours_timezone": g.quiet_hours_timezone,
            "patrol_provider_id": g.patrol_provider_id,
            "patrol_prompt_mode": g.patrol_prompt_mode,
            "patrol_persona_id": g.patrol_persona_id,
            "patrol_custom_prompt": g.patrol_custom_prompt,
            "patrol_max_steps": g.patrol_max_steps,
            "patrol_include_conversation_context": g.patrol_include_conversation_context,
            "patrol_conversation_turns": g.patrol_conversation_turns,
            "sync_patrol_to_conversation": g.sync_patrol_to_conversation,
            "reuse_active_llm_tools": g.reuse_active_llm_tools,
            "default_read_limit": g.default_read_limit,
            "max_read_limit": g.max_read_limit,
            "max_read_chars": g.max_read_chars,
            "enable_image_caption": g.enable_image_caption,
            "other_bot_ids": list(g.other_bot_ids),
            "enable_bot_loop_limit": g.enable_bot_loop_limit,
            "max_consecutive_bot_turns": g.max_consecutive_bot_turns,
            "min_reply_interval_seconds": g.min_reply_interval_seconds,
            "max_sends_per_turn": g.max_sends_per_turn,
        }
        sources: dict[str, str] = {k: "global" for k in merged}

        for layer_name, layer in (
            ("webui", self._webui_overrides.get(gid, {})),
            ("runtime", self._runtime_overrides.get(gid, {})),
        ):
            for k, v in layer.items():
                if k == "other_bot_ids":
                    # Merge group bot IDs as union with global bot IDs while keeping order
                    combined = list(dict.fromkeys([*merged["other_bot_ids"], *v]))
                    merged[k] = combined
                else:
                    merged[k] = v
                sources[k] = layer_name

        # Ensure default_read_limit never exceeds max_read_limit
        if merged["default_read_limit"] > merged["max_read_limit"]:
            merged["default_read_limit"] = merged["max_read_limit"]

        return EffectiveGroupConfig(group_id=gid, override_sources=sources, **merged)

    def set_group_override(self, group_id: str, key: str, value: Any) -> EffectiveGroupConfig:
        gid = str(group_id).strip()
        if not gid:
            raise ValueError("group_id 不能为空")
        norm_key = "patrol_image_mode" if key == "patrol_pass_images" else key
        validator = GROUP_OVERRIDE_VALIDATORS.get(norm_key)
        if validator is None:
            valid_keys = ", ".join(sorted(GROUP_OVERRIDE_VALIDATORS.keys()))
            raise ValueError(f"不支持的分群配置项: {key}。支持项: {valid_keys}")
        typed_value = validator(value)
        group_map = self._runtime_overrides.setdefault(gid, {})
        group_map[norm_key] = typed_value
        self._save_runtime_overrides()
        if self._on_group_changed is not None:
            self._on_group_changed(gid)
        return self.get_group_config(gid)

    def reset_group_override(self, group_id: str, key: str | None = None) -> EffectiveGroupConfig:
        gid = str(group_id).strip()
        if key is None:
            self._runtime_overrides.pop(gid, None)
        else:
            if key not in GROUP_OVERRIDE_VALIDATORS:
                raise ValueError(f"不支持的分群配置项: {key}")
            group_map = self._runtime_overrides.get(gid)
            if group_map:
                group_map.pop(key, None)
                if not group_map:
                    self._runtime_overrides.pop(gid, None)
        self._save_runtime_overrides()
        if self._on_group_changed is not None:
            self._on_group_changed(gid)
        return self.get_group_config(gid)

    def list_overridden_groups(self) -> dict[str, dict[str, Any]]:
        all_groups = sorted(set(self._webui_overrides.keys()) | set(self._runtime_overrides.keys()))
        result: dict[str, dict[str, Any]] = {}
        for gid in all_groups:
            merged: dict[str, Any] = {}
            if gid in self._webui_overrides:
                merged.update(self._webui_overrides[gid])
            if gid in self._runtime_overrides:
                merged.update(self._runtime_overrides[gid])
            result[gid] = merged
        return result

    def set_on_group_changed(self, callback: Callable[[str], None] | None) -> None:
        self._on_group_changed = callback
