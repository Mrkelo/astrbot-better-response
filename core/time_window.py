"""Time-of-day window parsing and matching for patrol schedules and quiet hours."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_RANGE_RE = re.compile(r"^\s*(\d{1,2})[:：](\d{2})\s*[-~～]\s*(\d{1,2})[:：](\d{2})\s*$")


@dataclass(slots=True, frozen=True)
class TimeRange:
    """Half-open time-of-day range [start_minute, end_minute), supporting midnight wrap."""

    start_minute: int  # 0..1439
    end_minute: int    # 1..1440 (or < start_minute when wrapping midnight)
    raw: str

    def contains(self, minute_of_day: int) -> bool:
        """Return True if minute_of_day (0..1439) falls inside this range."""
        if self.start_minute == self.end_minute:
            return True  # e.g. 00:00-00:00 means full day
        if self.start_minute < self.end_minute:
            return self.start_minute <= minute_of_day < self.end_minute
        # Crosses midnight, e.g. 23:00-08:00 -> [1380, 1440) U [0, 480)
        return minute_of_day >= self.start_minute or minute_of_day < self.end_minute


def parse_time_range(expr: str) -> TimeRange:
    """Parse 'HH:MM-HH:MM' into a validated TimeRange."""
    text = str(expr or "").strip()
    match = _RANGE_RE.match(text)
    if not match:
        raise ValueError(f"时间段格式无效: {expr!r}，请使用 HH:MM-HH:MM（如 23:00-08:00 或 09:00-22:30）")

    sh, sm, eh, em = (int(match.group(i)) for i in range(1, 5))
    if not (0 <= sh <= 23 and 0 <= sm <= 59):
        raise ValueError(f"开始时间无效: {expr!r}")
    if eh == 24 and em == 0:
        end_minute = 1440
    elif 0 <= eh <= 23 and 0 <= em <= 59:
        end_minute = eh * 60 + em
    else:
        raise ValueError(f"结束时间无效: {expr!r}")

    start_minute = sh * 60 + sm
    normalized = f"{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}"
    return TimeRange(start_minute=start_minute, end_minute=end_minute, raw=normalized)


def parse_time_ranges(raw_items: list[str] | tuple[str, ...]) -> list[TimeRange]:
    """Validate and normalize a list of HH:MM-HH:MM strings."""
    return [parse_time_range(item) for item in raw_items if str(item).strip()]


def resolve_local_datetime(
    *,
    now_epoch: float | None = None,
    timezone_name: str = "",
) -> datetime:
    """Resolve current datetime in configured IANA timezone or system local timezone."""
    tz = None
    tz_str = str(timezone_name or "").strip()
    if tz_str:
        try:
            tz = ZoneInfo(tz_str)
        except Exception:
            tz = None
    if now_epoch is not None:
        utc_dt = datetime.fromtimestamp(now_epoch, tz=timezone.utc)
        return utc_dt.astimezone(tz) if tz is not None else utc_dt.astimezone()
    return datetime.now(tz=tz) if tz is not None else datetime.now().astimezone()


def check_patrol_time_window(
    *,
    quiet_hours_enabled: bool,
    quiet_hours: list[str],
    patrol_active_hours: list[str],
    timezone_name: str = "",
    now_epoch: float | None = None,
) -> tuple[bool, str]:
    """Check whether proactive patrol is allowed at the current time.

    Returns:
        (allowed, reason)
    """
    if not patrol_active_hours and not (quiet_hours_enabled and quiet_hours):
        return True, "ok"

    dt = resolve_local_datetime(now_epoch=now_epoch, timezone_name=timezone_name)
    minute_of_day = dt.hour * 60 + dt.minute

    if patrol_active_hours:
        try:
            active_ranges = parse_time_ranges(patrol_active_hours)
        except ValueError:
            active_ranges = []
        if active_ranges and not any(r.contains(minute_of_day) for r in active_ranges):
            window_desc = ",".join(r.raw for r in active_ranges)
            return False, f"outside_patrol_active_hours({dt.strftime('%H:%M')} not in {window_desc})"

    if quiet_hours_enabled and quiet_hours:
        try:
            quiet_ranges = parse_time_ranges(quiet_hours)
        except ValueError:
            quiet_ranges = []
        for rng in quiet_ranges:
            if rng.contains(minute_of_day):
                return False, f"quiet_hours_active({dt.strftime('%H:%M')} in {rng.raw})"

    return True, "ok"
