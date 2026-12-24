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
