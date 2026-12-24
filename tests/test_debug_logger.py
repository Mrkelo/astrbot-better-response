"""Tests for PluginDebugLogger persistence, redaction, rotation, and cleanup."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from astrbot_better_response.core.debug_logger import PluginDebugLogger


def test_debug_logger_persistence_redaction_and_tail(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    dlog = PluginDebugLogger(log_dir, enabled=False, retention_days=7, max_mb=1)

    # When debug_mode=False, debug/info are skipped, while error/warning still persist
    dlog.debug("route", "should_not_appear", group_id="100")
    assert dlog.tail(10) == []

    dlog.error(
        "llm_turn",
        "request failed Bearer sk-secret-12345",
        group_id="100",
        exc=RuntimeError("boom"),
        payload={"api_key": "sk-topsecret", "noreply_token": "<NOREPLY>", "ok": "yes"},
    )
    lines = dlog.tail(10)
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["level"] == "ERROR"
    assert "sk-secret-12345" not in rec["msg"]
    assert "<REDACTED>" in rec["msg"]
    assert rec["payload"]["api_key"] == "<REDACTED>"
    assert rec["payload"]["noreply_token"] == "<NOREPLY>"
    assert "RuntimeError: boom" in rec["payload"]["traceback"]

    # Turn debug_mode ON at runtime
    dlog.set_enabled(True)
    dlog.debug("patrol", "started patrol", group_id="100", trace_id="abcd1234", payload={"unread": 5})
    lines2 = dlog.tail(10)
    assert len(lines2) == 2
    rec2 = json.loads(lines2[-1])
    assert rec2["level"] == "DEBUG"
    assert rec2["trace_id"] == "abcd1234"
    assert rec2["payload"]["unread"] == 5


def test_debug_logger_cleanup_expired(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    dlog = PluginDebugLogger(log_dir, enabled=True, retention_days=3)

    now = datetime.now().astimezone()
    old_file = log_dir / f"better_response-{(now - timedelta(days=10)).strftime('%Y-%m-%d')}.log"
    recent_file = log_dir / f"better_response-{(now - timedelta(days=1)).strftime('%Y-%m-%d')}.log"
    old_file.write_text("old\n", encoding="utf-8")
    recent_file.write_text("recent\n", encoding="utf-8")

    removed = dlog.cleanup_expired(now=now)
    assert removed == 1
    assert not old_file.exists()
    assert recent_file.exists()


def test_debug_logger_size_rotation(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    dlog = PluginDebugLogger(log_dir, enabled=True, retention_days=7, max_mb=1)
    # Force a small threshold to trigger rotation cleanly
    dlog._max_bytes = 200
    dlog.debug("route", "a" * 220, group_id="100")
    dlog.debug("route", "second_line_after_rotate", group_id="100")

    files = sorted(log_dir.glob("better_response-*.log"))
    assert len(files) >= 2
    assert any("second_line_after_rotate" in line for line in dlog.tail(5))

