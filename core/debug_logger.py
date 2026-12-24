"""Persistent debug logger independent of AstrBot global log_level."""

from __future__ import annotations

import json
import os
import re
import threading
import traceback
import uuid
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

try:
    from astrbot.api import logger as astrbot_logger
except Exception:  # pragma: no cover - local unit test fallback
    import logging

    astrbot_logger = logging.getLogger("astrbot_plugin_better_response")

_SENSITIVE_KEY_RE = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|authorization|cookie)",
    re.IGNORECASE,
)
_INLINE_SECRET_RE = re.compile(
    r"(Bearer\s+)[A-Za-z0-9._\-]+|((?:api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?)([^'\"\s,}]+)",
    re.IGNORECASE,
)
_LOG_FILE_PREFIX = "better_response-"
_LOG_FILE_SUFFIX = ".log"


def _redact_string(text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        if match.group(1):
            return f"{match.group(1)}<REDACTED>"
        return f"{match.group(2)}<REDACTED>"

    return _INLINE_SECRET_RE.sub(_repl, text)


def redact_value(value: Any, *, max_str_len: int = 2000) -> Any:
    """Recursively redact sensitive fields and cap oversized strings."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _SENSITIVE_KEY_RE.search(key_str) and key_str.lower() not in {
                "noreply_token",
                "matched_by_token",
                "max_tokens",
            }:
                sanitized[key_str] = "<REDACTED>"
            else:
                sanitized[key_str] = redact_value(v, max_str_len=max_str_len)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [redact_value(item, max_str_len=max_str_len) for item in value]
    if isinstance(value, str):
        cleaned = _redact_string(value)
        if len(cleaned) > max_str_len:
            return f"{cleaned[:max_str_len]}...<truncated len={len(cleaned)}>"
        return cleaned
    return value


class PluginDebugLogger:
    """File-backed diagnostic logger with daily files, size rotation, and secret redaction."""

    def __init__(
        self,
        log_dir: Path,
        *,
        enabled: bool = False,
        retention_days: int = 7,
        max_mb: int = 20,
        log_prompt_payload: bool = True,
    ) -> None:
        self._log_dir = Path(log_dir)
        self._enabled = bool(enabled)
        self._retention_days = max(1, int(retention_days))
        self._max_bytes = max(1, int(max_mb)) * 1024 * 1024
        self._log_prompt_payload = bool(log_prompt_payload)
        self._lock = threading.Lock()
        self._log_dir.mkdir(parents=True, exist_ok=True)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def log_dir(self) -> Path:
        return self._log_dir

    @property
    def log_prompt_payload(self) -> bool:
        return self._log_prompt_payload

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = bool(enabled)

    def reconfigure(
        self,
        *,
        log_dir: Path | None = None,
        enabled: bool | None = None,
        retention_days: int | None = None,
        max_mb: int | None = None,
        log_prompt_payload: bool | None = None,
    ) -> None:
        with self._lock:
            if log_dir is not None:
                self._log_dir = Path(log_dir)
                self._log_dir.mkdir(parents=True, exist_ok=True)
            if enabled is not None:
                self._enabled = bool(enabled)
            if retention_days is not None:
                self._retention_days = max(1, int(retention_days))
            if max_mb is not None:
                self._max_bytes = max(1, int(max_mb)) * 1024 * 1024
            if log_prompt_payload is not None:
                self._log_prompt_payload = bool(log_prompt_payload)

    @staticmethod
    def new_trace_id() -> str:
        return uuid.uuid4().hex[:8]

    def current_log_file(self, now: datetime | None = None) -> Path:
        dt = now or datetime.now().astimezone()
        return self._log_dir / f"{_LOG_FILE_PREFIX}{dt.strftime('%Y-%m-%d')}{_LOG_FILE_SUFFIX}"

    def _rotate_if_needed(self, path: Path) -> None:
        if not path.exists():
            return
        try:
            size = path.stat().st_size
        except OSError:
            return
        if size < self._max_bytes:
            return
        ts_tag = datetime.now().strftime("%H%M%S")
        rotated = path.with_name(f"{path.stem}.{ts_tag}{path.suffix}")
        idx = 1
        while rotated.exists():
            rotated = path.with_name(f"{path.stem}.{ts_tag}.{idx}{path.suffix}")
            idx += 1
        os.replace(path, rotated)

    def _write_record(
        self,
        level: str,
        event_type: str,
        message: str,
        *,
        group_id: str | None = None,
        trace_id: str | None = None,
        payload: dict[str, Any] | None = None,
        mirror_console: bool = False,
    ) -> None:
        now = datetime.now().astimezone()
        record: dict[str, Any] = {
            "ts": now.isoformat(timespec="milliseconds"),
            "level": level,
            "event": event_type,
            "group_id": group_id or "-",
            "trace_id": trace_id or "-",
            "msg": _redact_string(message),
        }
        if payload is not None:
            record["payload"] = redact_value(payload)
        line = json.dumps(record, ensure_ascii=False)

        with self._lock:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            target = self.current_log_file(now)
            self._rotate_if_needed(target)
            with target.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

        if mirror_console:
            summary = f"[BetterResponse][{level}][{event_type}][g={record['group_id']}][t={record['trace_id']}] {record['msg']}"
            if level == "ERROR":
                astrbot_logger.error(summary)
            elif level == "WARNING":
                astrbot_logger.warning(summary)
            else:
                astrbot_logger.info(summary)

    def debug(
        self,
        event_type: str,
        message: str,
        *,
        group_id: str | None = None,
        trace_id: str | None = None,
        payload: dict[str, Any] | None = None,
        is_prompt_payload: bool = False,
    ) -> None:
        if not self._enabled:
            return
        effective_payload = payload
        if is_prompt_payload and not self._log_prompt_payload:
            effective_payload = None
        self._write_record(
            "DEBUG",
            event_type,
            message,
            group_id=group_id,
            trace_id=trace_id,
            payload=effective_payload,
            mirror_console=True,
        )

    def info(
        self,
        event_type: str,
        message: str,
        *,
        group_id: str | None = None,
        trace_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if not self._enabled:
            return
        self._write_record(
            "INFO",
            event_type,
            message,
            group_id=group_id,
            trace_id=trace_id,
            payload=payload,
            mirror_console=True,
        )

    def warning(
        self,
        event_type: str,
        message: str,
        *,
        group_id: str | None = None,
        trace_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        # Warnings always persist so operational hazards (e.g. active_reply enabled) are visible.
        self._write_record(
            "WARNING",
            event_type,
            message,
            group_id=group_id,
            trace_id=trace_id,
            payload=payload,
            mirror_console=True,
        )

    def error(
        self,
        event_type: str,
        message: str,
        *,
        group_id: str | None = None,
        trace_id: str | None = None,
        exc: BaseException | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        # Errors always persist even when debug_mode=False so post-mortem troubleshooting works.
        merged = dict(payload or {})
        if exc is not None:
            merged["error_type"] = type(exc).__name__
            merged["error_detail"] = str(exc)
            merged["traceback"] = "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            )
        self._write_record(
            "ERROR",
            event_type,
            message,
            group_id=group_id,
            trace_id=trace_id,
            payload=merged or None,
            mirror_console=True,
        )

    def cleanup_expired(self, now: datetime | None = None) -> int:
        """Delete log files older than retention_days. Returns deleted file count."""
        ref = now or datetime.now().astimezone()
        cutoff_date = (ref - timedelta(days=self._retention_days)).date()
        removed = 0
        with self._lock:
            if not self._log_dir.exists():
                return 0
            for path in self._log_dir.glob(f"{_LOG_FILE_PREFIX}*{_LOG_FILE_SUFFIX}"):
                stem = path.name[len(_LOG_FILE_PREFIX) :]
                date_part = stem[:10]
                try:
                    file_date = datetime.strptime(date_part, "%Y-%m-%d").date()
                except ValueError:
                    continue
                if file_date < cutoff_date:
                    try:
                        path.unlink()
                        removed += 1
                    except OSError:
                        continue
        return removed

    def tail(self, lines: int = 30) -> list[str]:
        """Return the last N lines from the latest available log file."""
        limit = max(1, min(int(lines), 200))
        with self._lock:
            if not self._log_dir.exists():
                return []
            candidates = sorted(
                self._log_dir.glob(f"{_LOG_FILE_PREFIX}*{_LOG_FILE_SUFFIX}"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not candidates:
                return []
            buf: deque[str] = deque(maxlen=limit)
            with candidates[0].open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    buf.append(raw.rstrip("\r\n"))
            return list(buf)
