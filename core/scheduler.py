"""Per-group independent patrol scheduler with live rescheduling and daily cleanup."""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any

from ..storage.cache_store import SQLiteGroupCacheStore
from .agent_runner import AutonomousPatrolRunner, PatrolRunOutcome
from .config_manager import GroupConfigManager
from .debug_logger import PluginDebugLogger


class PerGroupPatrolScheduler:
    """Single lightweight asyncio loop scheduling each group on its own dynamic interval."""

    def __init__(
        self,
        *,
        cache_store: SQLiteGroupCacheStore,
        config_manager: GroupConfigManager,
        patrol_runner: AutonomousPatrolRunner,
        debug_logger: PluginDebugLogger,
        tick_seconds: float = 2.0,
    ) -> None:
        self._cache_store = cache_store
        self._config_manager = config_manager
        self._patrol_runner = patrol_runner
        self._debug_logger = debug_logger
        self._tick_seconds = max(0.05, float(tick_seconds))

        self._task: asyncio.Task[None] | None = None
        self._paused: bool = False
        self._next_patrol_at: dict[str, float] = {}
        self._group_locks: dict[str, asyncio.Lock] = {}
        self._threshold_tasks: dict[str, asyncio.Task[PatrolRunOutcome | None]] = {}
        self._last_cleanup_epoch: float = 0.0
        self._bot_identity: dict[str, tuple[str, str]] = {}  # group_id -> (self_id, self_name)

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def set_paused(self, paused: bool) -> None:
        self._paused = bool(paused)

    def remember_bot_identity(self, group_id: str, self_id: str, self_name: str) -> None:
        if self_id:
            self._bot_identity[str(group_id)] = (str(self_id), str(self_name or "bot"))

    def _compute_next_due(self, group_id: str, now: float) -> float | None:
        cfg = self._config_manager.get_group_config(group_id)
        if cfg.patrol_interval_seconds <= 0:
            return None
        base = float(cfg.patrol_interval_seconds)
        jitter = float(cfg.patrol_jitter_seconds)
        delta = random.uniform(-jitter, jitter) if jitter > 0 else 0.0
        delay = max(5.0, base + delta)
        return now + delay

    def reschedule_group(self, group_id: str, *, now: float | None = None) -> float | None:
        """Recalculate next patrol timestamp immediately after dynamic config updates."""
        gid = str(group_id).strip()
        ts = now if now is not None else time.time()
        next_due = self._compute_next_due(gid, ts)
        if next_due is None:
            self._next_patrol_at.pop(gid, None)
            self._debug_logger.debug(
                "config",
                f"群 {gid} 定时巡检已关闭 (patrol_interval_seconds=0)",
                group_id=gid,
            )
            return None
        self._next_patrol_at[gid] = next_due
        self._debug_logger.debug(
            "config",
            f"已重算群 {gid} 下次巡检时间 (+{round(next_due - ts, 1)}s)",
            group_id=gid,
        )
        return next_due

    def get_next_patrol_remaining(self, group_id: str, *, now: float | None = None) -> float | None:
        due = self._next_patrol_at.get(str(group_id))
        if due is None:
            return None
        ts = now if now is not None else time.time()
        return max(0.0, round(due - ts, 1))

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="better_response_patrol_scheduler")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

        pending = [t for t in self._threshold_tasks.values() if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._threshold_tasks.clear()

    def trigger_threshold_patrol(
        self,
        group_id: str,
        *,
        unread_count: int,
        threshold: int,
    ) -> asyncio.Task[PatrolRunOutcome | None] | None:
        """Schedule an early background patrol when unread messages reach threshold.

        Deduplicates bursts per group, respects cooldown/quiet hours (force=False),
        and resets the group's next periodic patrol timer upon execution.
        """
        gid = str(group_id).strip()
        if self._paused or not self._config_manager.global_config.enabled:
            return None
        existing = self._threshold_tasks.get(gid)
        if existing is not None and not existing.done():
            return None
        lock = self._get_lock(gid)
        if lock.locked():
            return None

        self._debug_logger.debug(
            "patrol",
            f"未读消息达到阈值 ({unread_count}/{threshold})，异步触发提前巡检",
            group_id=gid,
            payload={"unread_count": unread_count, "threshold": threshold},
        )

        async def _run() -> PatrolRunOutcome | None:
            self_id, self_name = self._bot_identity.get(gid, ("bot", "bot"))
            try:
                async with lock:
                    outcome = await self._patrol_runner.run_group_patrol(
                        gid,
                        force=False,
                        bot_self_id=self_id,
                        bot_self_name=self_name,
                    )
                    if outcome.executed:
                        next_due = self._compute_next_due(gid, time.time())
                        if next_due is None:
                            self._next_patrol_at.pop(gid, None)
                        else:
                            self._next_patrol_at[gid] = next_due
                    return outcome
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._debug_logger.error("patrol", f"阈值触发巡检异常: {exc}", group_id=gid, exc=exc)
                return None
            finally:
                if self._threshold_tasks.get(gid) is task:
                    self._threshold_tasks.pop(gid, None)

        task: asyncio.Task[PatrolRunOutcome | None] = asyncio.create_task(
            _run(),
            name=f"better_response_threshold_patrol_{gid}",
        )
        self._threshold_tasks[gid] = task
        return task

    def _get_lock(self, group_id: str) -> asyncio.Lock:
        lock = self._group_locks.get(group_id)
        if lock is None:
            lock = asyncio.Lock()
            self._group_locks[group_id] = lock
        return lock

    async def run_group_now(self, group_id: str, *, force: bool = True) -> PatrolRunOutcome:
        """Manually trigger one group patrol immediately (serialized by per-group lock)."""
        gid = str(group_id).strip()
        lock = self._get_lock(gid)
        self_id, self_name = self._bot_identity.get(gid, ("bot", "bot"))
        async with lock:
            outcome = await self._patrol_runner.run_group_patrol(
                gid,
                force=force,
                bot_self_id=self_id,
                bot_self_name=self_name,
            )
            next_due = self._compute_next_due(gid, time.time())
            if next_due is None:
                self._next_patrol_at.pop(gid, None)
            else:
                self._next_patrol_at[gid] = next_due
            return outcome

    async def tick_once(self, *, now: float | None = None) -> list[PatrolRunOutcome]:
        """Execute one scheduler sweep (also directly testable in unit tests)."""
        ts = now if now is not None else time.time()

        # Daily maintenance: clean expired SQLite records and debug log files
        if ts - self._last_cleanup_epoch >= 86400:
            self._last_cleanup_epoch = ts
            try:
                deleted_msgs = await self._cache_store.cleanup_expired(
                    self._config_manager.global_config.cache_retention_days,
                    now_epoch=ts,
                )
                deleted_logs = self._debug_logger.cleanup_expired()
                if deleted_msgs > 0 or deleted_logs > 0:
                    self._debug_logger.info(
                        "patrol",
                        f"过期清理完成：删除缓存消息 {deleted_msgs} 条，旧日志 {deleted_logs} 个",
                    )
            except Exception as exc:
                self._debug_logger.error("patrol", f"过期清理异常: {exc}", exc=exc)

        if self._paused or not self._config_manager.global_config.enabled:
            return []

        states = await self._cache_store.list_groups()
        outcomes: list[PatrolRunOutcome] = []
        for st in states:
            gid = st.group_id
            if not self._config_manager.is_group_allowed(gid):
                continue
            gcfg = self._config_manager.get_group_config(gid)
            if not gcfg.patrol_enabled or gcfg.patrol_interval_seconds <= 0:
                self._next_patrol_at.pop(gid, None)
                continue

            due = self._next_patrol_at.get(gid)
            if due is None:
                # First observation of this group: schedule one interval from now
                next_due = self._compute_next_due(gid, ts)
                if next_due is not None:
                    self._next_patrol_at[gid] = next_due
                continue
            if ts < due:
                continue

            lock = self._get_lock(gid)
            if lock.locked():
                continue

            self_id, self_name = self._bot_identity.get(gid, ("bot", "bot"))
            async with lock:
                next_due = self._compute_next_due(gid, time.time())
                if next_due is None:
                    self._next_patrol_at.pop(gid, None)
                else:
                    self._next_patrol_at[gid] = next_due
                outcome = await self._patrol_runner.run_group_patrol(
                    gid,
                    force=False,
                    bot_self_id=self_id,
                    bot_self_name=self_name,
                )
                outcomes.append(outcome)

        return outcomes

    async def _loop(self) -> None:
        try:
            while True:
                try:
                    await self.tick_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._debug_logger.error("patrol", f"调度循环异常: {exc}", exc=exc)
                await asyncio.sleep(self._tick_seconds)
        except asyncio.CancelledError:
            return
