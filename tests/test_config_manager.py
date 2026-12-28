"""Tests for global + WebUI + runtime per-group dynamic configuration."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from astrbot_better_response.core.config_manager import GroupConfigManager


def test_three_layer_merge_and_persistence(tmp_path: Path) -> None:
    raw = {
        "routing": {"enabled": True, "group_whitelist": ["100", "200"]},
        "cache": {"default_read_limit": 25, "max_read_limit": 80, "max_read_chars": 9000},
        "patrol": {
            "patrol_interval_seconds": 60,
            "patrol_provider_id": "openai/gpt-4o-mini",
            "patrol_prompt_mode": "reuse_persona",
        },
        "guard": {
            "other_bot_ids": ["90001"],
            "enable_bot_loop_limit": False,
            "max_consecutive_bot_turns": 3,
        },
        "group_overrides_json": json.dumps(
            {
                "100": {
                    "patrol_interval_seconds": 45,
                    "patrol_prompt_mode": "custom",
                    "other_bot_ids": ["90002"],
                }
            }
        ),
    }

    changed_groups: list[str] = []
    mgr = GroupConfigManager(raw, tmp_path, on_group_changed=changed_groups.append)

    # Group 200 inherits global defaults
    cfg_200 = mgr.get_group_config("200")
    assert cfg_200.patrol_interval_seconds == 60
    assert cfg_200.patrol_provider_id == "openai/gpt-4o-mini"
    assert cfg_200.enable_bot_loop_limit is False
    assert cfg_200.default_read_limit == 25
    assert cfg_200.max_read_limit == 80
    assert cfg_200.override_sources["patrol_interval_seconds"] == "global"

    # Group 100 inherits WebUI override and merges other_bot_ids as union
    cfg_100 = mgr.get_group_config("100")
    assert cfg_100.patrol_interval_seconds == 45
    assert cfg_100.patrol_prompt_mode == "custom"
    assert cfg_100.other_bot_ids == ["90001", "90002"]
    assert cfg_100.override_sources["patrol_interval_seconds"] == "webui"

    # Runtime override takes highest priority, triggers callback, and persists to disk
    updated = mgr.set_group_override("100", "patrol_interval_seconds", "30")
    assert updated.patrol_interval_seconds == 30
    assert updated.override_sources["patrol_interval_seconds"] == "runtime"
    assert changed_groups == ["100"]

    # Reload from disk and verify persistence
    mgr2 = GroupConfigManager(raw, tmp_path)
    reloaded = mgr2.get_group_config("100")
    assert reloaded.patrol_interval_seconds == 30
    assert reloaded.override_sources["patrol_interval_seconds"] == "runtime"

    # Reset single key falls back to WebUI layer
    after_reset = mgr2.reset_group_override("100", "patrol_interval_seconds")
    assert after_reset.patrol_interval_seconds == 45
    assert after_reset.override_sources["patrol_interval_seconds"] == "webui"


def test_validation_and_read_limit_clamping(tmp_path: Path) -> None:
    mgr = GroupConfigManager({}, tmp_path)
    with pytest.raises(ValueError):
        mgr.set_group_override("100", "unknown_field", "1")
    with pytest.raises(ValueError):
        mgr.set_group_override("100", "patrol_interval_seconds", "5")  # 1..9 invalid
    # 0 disables periodic timer cleanly
    assert mgr.set_group_override("100", "patrol_interval_seconds", "0").patrol_interval_seconds == 0
    with pytest.raises(ValueError):
        mgr.set_group_override("100", "patrol_prompt_mode", "invalid_mode")
    with pytest.raises(ValueError):
        mgr.set_group_override("100", "quiet_hours", "25:00-08:00")

    mgr.set_group_override("100", "quiet_hours", "23:00-08:00, 12:30~14:00")
    assert mgr.get_group_config("100").quiet_hours == ["23:00-08:00", "12:30-14:00"]

    # default_read_limit should automatically clamp to max_read_limit
    mgr.set_group_override("100", "max_read_limit", 15)
    mgr.set_group_override("100", "default_read_limit", 50)
    cfg = mgr.get_group_config("100")
    assert cfg.max_read_limit == 15
    assert cfg.default_read_limit == 15

    # patrol_image_mode validation & legacy patrol_pass_images compatibility
    assert mgr.get_group_config("200").patrol_image_mode == "on_demand"
    assert mgr.set_group_override("200", "patrol_image_mode", "always").patrol_image_mode == "always"
    assert mgr.set_group_override("200", "patrol_image_mode", "off").patrol_image_mode == "off"
    assert mgr.set_group_override("200", "patrol_image_mode", "on_demand").patrol_image_mode == "on_demand"
    assert mgr.set_group_override("200", "patrol_pass_images", True).patrol_image_mode == "always"
    assert mgr.set_group_override("200", "patrol_pass_images", False).patrol_image_mode == "off"
    with pytest.raises(ValueError):
        mgr.set_group_override("200", "patrol_image_mode", "with_text_only")

    mgr_legacy = GroupConfigManager({"patrol": {"patrol_pass_images": False}}, tmp_path / "leg1")
    assert mgr_legacy.get_group_config("100").patrol_image_mode == "off"
    mgr_legacy2 = GroupConfigManager({"patrol": {"patrol_pass_images": True}}, tmp_path / "leg2")
    assert mgr_legacy2.get_group_config("100").patrol_image_mode == "always"


def test_group_whitelist_and_blacklist(tmp_path: Path) -> None:
    mgr = GroupConfigManager(
        {
            "routing": {
                "enabled": True,
                "group_whitelist": ["100", "200"],
                "group_blacklist": ["200"],
            }
        },
        tmp_path,
    )
    assert mgr.is_group_allowed("100") is True
    assert mgr.is_group_allowed("200") is False
    assert mgr.is_group_allowed("300") is False

    mgr.set_group_override("100", "enabled", False)
    assert mgr.is_group_allowed("100") is False


def test_storage_dirs_restricted_to_plugin_data_dir(tmp_path: Path) -> None:
    data_dir = (tmp_path / "plugin_data").resolve()
    outside_dir = (tmp_path / "outside").resolve()

    # Default empty values resolve inside data_dir
    mgr_default = GroupConfigManager({}, data_dir)
    assert mgr_default.resolve_cache_dir() == data_dir / "group_cache"
    assert mgr_default.resolve_debug_log_dir() == data_dir / "logs"

    # Relative subdirectories inside data_dir are allowed
    mgr_rel = GroupConfigManager(
        {"cache": {"cache_dir": "custom_cache"}, "debug": {"debug_log_dir": "custom/logs"}},
        data_dir,
    )
    assert mgr_rel.resolve_cache_dir() == data_dir / "custom_cache"
    assert mgr_rel.resolve_debug_log_dir() == data_dir / "custom" / "logs"

    # Absolute paths inside data_dir are allowed
    inside_abs = data_dir / "nested_cache"
    mgr_in_abs = GroupConfigManager({"cache": {"cache_dir": str(inside_abs)}}, data_dir)
    assert mgr_in_abs.resolve_cache_dir() == inside_abs

    # Traversal (../) and external absolute paths must fall back to defaults inside data_dir
    mgr_escape = GroupConfigManager(
        {
            "cache": {"cache_dir": "../outside/cache"},
            "debug": {"debug_log_dir": str(outside_dir / "logs")},
        },
        data_dir,
    )
    assert mgr_escape.resolve_cache_dir() == data_dir / "group_cache"
    assert mgr_escape.resolve_debug_log_dir() == data_dir / "logs"
