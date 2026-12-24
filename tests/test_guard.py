"""Tests for cooldown and optional multi-bot loop guardrails."""

from __future__ import annotations

from pathlib import Path

from astrbot_better_response.core.config_manager import GroupConfigManager
from astrbot_better_response.core.guard import (
    can_allow_direct_wake,
    can_send_in_turn,
    can_trigger_patrol,
    classify_sender,
)
from astrbot_better_response.storage.models import GroupState


def test_default_bot_loop_limit_disabled_lets_llm_decide(tmp_path: Path) -> None:
    mgr = GroupConfigManager(
        {"guard": {"other_bot_ids": ["88888"], "enable_bot_loop_limit": False, "max_consecutive_bot_turns": 1}},
        tmp_path,
    )
    cfg = mgr.get_group_config("100")
    assert classify_sender("88888", "11111", cfg) == "other_bot"
    assert classify_sender("11111", "11111", cfg) == "self"
    assert classify_sender("22222", "11111", cfg) == "user"

    st = GroupState(
        group_id="100",
        umo="default:GroupMessage:100",
        last_seq=10,
        last_read_seq=8,
        consecutive_bot_turns=99,  # huge number, but limit is disabled by default
    )
    assert can_allow_direct_wake(st, "other_bot", cfg).allowed is True
    assert can_trigger_patrol(st, cfg, has_human_unread=False, now_epoch=5000.0).allowed is True
    assert can_send_in_turn(st, 0, cfg, has_human_unread=False).allowed is True


def test_enabled_bot_loop_limit_and_cooldown_and_send_cap(tmp_path: Path) -> None:
    mgr = GroupConfigManager(
        {
            "guard": {
                "other_bot_ids": ["88888"],
                "enable_bot_loop_limit": True,
                "max_consecutive_bot_turns": 2,
                "min_reply_interval_seconds": 30,
                "max_sends_per_turn": 2,
            }
        },
        tmp_path,
    )
    cfg = mgr.get_group_config("100")

    st_capped = GroupState(
        group_id="100",
        umo="default:GroupMessage:100",
        last_seq=10,
        last_read_seq=8,
        last_bot_reply_epoch=1000.0,
        consecutive_bot_turns=2,
    )
    # Direct wake from other bot is blocked once turns >= 2
    dec_wake = can_allow_direct_wake(st_capped, "other_bot", cfg)
    assert dec_wake.allowed is False
    assert "bot_loop_limit_reached" in dec_wake.reason

    # Human direct wake still allowed
    assert can_allow_direct_wake(st_capped, "user", cfg).allowed is True

    # Cooldown active at t=1010 (< 30s since 1000)
    dec_cd = can_trigger_patrol(st_capped, cfg, has_human_unread=True, now_epoch=1010.0)
    assert dec_cd.allowed is False
    assert "cooldown_active" in dec_cd.reason

    # After cooldown (t=1040), patrol still blocked if no human unread and turns >= 2
    dec_loop = can_trigger_patrol(st_capped, cfg, has_human_unread=False, now_epoch=1040.0)
    assert dec_loop.allowed is False
    assert "bot_loop_limit_reached" in dec_loop.reason

    # If a real human sent an unread message, patrol is allowed again
    assert can_trigger_patrol(st_capped, cfg, has_human_unread=True, now_epoch=1040.0).allowed is True

    # Per-turn send cap enforced even for human messages
    assert can_send_in_turn(st_capped, 0, cfg, has_human_unread=True).allowed is True
    assert can_send_in_turn(st_capped, 1, cfg, has_human_unread=True).allowed is True
    dec_cap = can_send_in_turn(st_capped, 2, cfg, has_human_unread=True)
    assert dec_cap.allowed is False
    assert "max_sends_per_turn_reached" in dec_cap.reason


def test_patrol_quiet_hours_and_active_hours_windows(tmp_path: Path) -> None:
    from datetime import datetime, timezone, timedelta

    tz8 = timezone(timedelta(hours=8))

    def _ts(hour: int, minute: int) -> float:
        return datetime(2026, 12, 24, hour, minute, tzinfo=tz8).timestamp()

    mgr = GroupConfigManager(
        {
            "patrol": {
                "quiet_hours_enabled": True,
                "quiet_hours": ["23:00-08:00", "12:30-14:00"],
                "patrol_active_hours": ["08:00-23:30"],
                "quiet_hours_timezone": "Asia/Shanghai",
            },
            "guard": {"min_reply_interval_seconds": 0},
        },
        tmp_path,
    )
    cfg = mgr.get_group_config("100")
    st = GroupState(
        group_id="100",
        umo="default:GroupMessage:100",
        last_seq=5,
        last_read_seq=3,
    )

    # 02:30 -> outside patrol_active_hours (and inside quiet_hours)
    d1 = can_trigger_patrol(st, cfg, has_human_unread=True, now_epoch=_ts(2, 30))
    assert d1.allowed is False
    assert "outside_patrol_active_hours" in d1.reason

    # 23:15 -> inside patrol_active_hours (08:00-23:30), blocked by midnight-wrapping quiet_hours (23:00-08:00)
    d2 = can_trigger_patrol(st, cfg, has_human_unread=True, now_epoch=_ts(23, 15))
    assert d2.allowed is False
    assert "quiet_hours_active" in d2.reason
    assert "23:00-08:00" in d2.reason

    # 13:00 -> blocked by midday nap quiet_hours (12:30-14:00)
    d3 = can_trigger_patrol(st, cfg, has_human_unread=True, now_epoch=_ts(13, 0))
    assert d3.allowed is False
    assert "12:30-14:00" in d3.reason

    # 08:00 (end exclusive) & 14:00 (end exclusive) & 21:15 -> allowed!
    assert can_trigger_patrol(st, cfg, has_human_unread=True, now_epoch=_ts(8, 0)).allowed is True
    assert can_trigger_patrol(st, cfg, has_human_unread=True, now_epoch=_ts(14, 0)).allowed is True
    assert can_trigger_patrol(st, cfg, has_human_unread=True, now_epoch=_ts(21, 15)).allowed is True

    # Disable quiet_hours per-group -> 13:00 becomes allowed
    mgr.set_group_override("100", "quiet_hours_enabled", False)
    cfg_off = mgr.get_group_config("100")
    assert can_trigger_patrol(st, cfg_off, has_human_unread=True, now_epoch=_ts(13, 0)).allowed is True

