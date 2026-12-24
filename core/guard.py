"""Cooldown and optional multi-bot loop guardrails."""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..storage.models import GroupState

from .config_manager import EffectiveGroupConfig
from .time_window import check_patrol_time_window


@dataclass(slots=True, frozen=True)
class GuardDecision:
    allowed: bool
    reason: str = "ok"


def classify_sender(
    sender_id: str,
    self_id: str,
    cfg: EffectiveGroupConfig,
) -> str:
    """Classify sender as 'self', 'other_bot', or 'user'."""
    sid = str(sender_id or "").strip()
    if sid and sid == str(self_id or "").strip():
        return "self"
    if sid and sid in set(cfg.other_bot_ids):
        return "other_bot"
    return "user"


def can_allow_direct_wake(
    state: GroupState | None,
    sender_role: str,
    cfg: EffectiveGroupConfig,
) -> GuardDecision:
    """Decide whether a direct @Bot/wake-prefix event may proceed to AstrBot native LLM.

    By default `enable_bot_loop_limit` is False, so multi-bot chats are NOT hard-capped
    and LLM autonomously decides via <NOREPLY>.
    """
    if sender_role == "self":
        return GuardDecision(False, "ignore_self_message")
    if not cfg.enable_bot_loop_limit:
        return GuardDecision(True, "bot_loop_limit_disabled")
    if sender_role != "other_bot":
        return GuardDecision(True, "human_sender")

    turns = state.consecutive_bot_turns if state is not None else 0
    if turns >= cfg.max_consecutive_bot_turns:
        return GuardDecision(
            False,
            f"bot_loop_limit_reached({turns}/{cfg.max_consecutive_bot_turns})",
        )
    return GuardDecision(True, "within_bot_loop_limit")


def can_trigger_patrol(
    state: GroupState,
    cfg: EffectiveGroupConfig,
    *,
    has_human_unread: bool,
    now_epoch: float | None = None,
) -> GuardDecision:
    """Zero-token pre-filter executed before waking LLM for scheduled group patrol."""
    if not cfg.enabled:
        return GuardDecision(False, "group_disabled")
    if not cfg.patrol_enabled:
        return GuardDecision(False, "patrol_disabled")
    if state.unread_count <= 0:
        return GuardDecision(False, "no_unread_messages")

    now = now_epoch if now_epoch is not None else time.time()
    time_allowed, time_reason = check_patrol_time_window(
        quiet_hours_enabled=cfg.quiet_hours_enabled,
        quiet_hours=cfg.quiet_hours,
        patrol_active_hours=cfg.patrol_active_hours,
        timezone_name=cfg.quiet_hours_timezone,
        now_epoch=now,
    )
    if not time_allowed:
        return GuardDecision(False, time_reason)

    if cfg.min_reply_interval_seconds > 0 and state.last_bot_reply_epoch > 0:
        elapsed = now - state.last_bot_reply_epoch
        if elapsed < cfg.min_reply_interval_seconds:
            remaining = round(cfg.min_reply_interval_seconds - elapsed, 1)
            return GuardDecision(False, f"cooldown_active({remaining}s_left)")

    if cfg.enable_bot_loop_limit and not has_human_unread:
        if state.consecutive_bot_turns >= cfg.max_consecutive_bot_turns:
            return GuardDecision(
                False,
                f"bot_loop_limit_reached({state.consecutive_bot_turns}/{cfg.max_consecutive_bot_turns})",
            )

    return GuardDecision(True, "ok")


def can_send_in_turn(
    state: GroupState | None,
    sent_count_in_turn: int,
    cfg: EffectiveGroupConfig,
    *,
    has_human_unread: bool = True,
) -> GuardDecision:
    """Hard guardrail enforced inside send_group_message tool."""
    if not cfg.enabled:
        return GuardDecision(False, "group_disabled")
    if sent_count_in_turn >= cfg.max_sends_per_turn:
        return GuardDecision(
            False,
            f"max_sends_per_turn_reached({sent_count_in_turn}/{cfg.max_sends_per_turn})",
        )
    if (
        cfg.enable_bot_loop_limit
        and state is not None
        and not has_human_unread
        and state.consecutive_bot_turns >= cfg.max_consecutive_bot_turns
    ):
        return GuardDecision(
            False,
            f"bot_loop_limit_reached({state.consecutive_bot_turns}/{cfg.max_consecutive_bot_turns})",
        )
    return GuardDecision(True, "ok")
