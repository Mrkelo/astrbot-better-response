"""SQLite (WAL mode) persistent store for group chat messages and cursor states."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .models import CachedMessage, GroupState, ReadMessagesResult

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS group_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    umo TEXT NOT NULL,
    msg_id TEXT NOT NULL DEFAULT '',
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    role TEXT NOT NULL,
    is_at_bot INTEGER NOT NULL DEFAULT 0,
    is_wake INTEGER NOT NULL DEFAULT 0,
    reply_to_msg_id TEXT NOT NULL DEFAULT '',
    mentions_json TEXT NOT NULL DEFAULT '[]',
    text TEXT NOT NULL DEFAULT '',
    media_json TEXT NOT NULL DEFAULT '[]',
    ts TEXT NOT NULL,
    epoch REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS group_states (
    group_id TEXT PRIMARY KEY,
    umo TEXT NOT NULL,
    last_seq INTEGER NOT NULL DEFAULT 0,
    last_read_seq INTEGER NOT NULL DEFAULT 0,
    last_message_epoch REAL NOT NULL DEFAULT 0,
    last_bot_reply_epoch REAL NOT NULL DEFAULT 0,
    consecutive_bot_turns INTEGER NOT NULL DEFAULT 0,
    last_human_epoch REAL NOT NULL DEFAULT 0,
    unread_has_mention INTEGER NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_gm_group_seq
    ON group_messages(group_id, seq);

CREATE INDEX IF NOT EXISTS idx_gm_epoch
    ON group_messages(epoch);

CREATE INDEX IF NOT EXISTS idx_gm_sender_epoch
    ON group_messages(sender_id, epoch DESC);

CREATE INDEX IF NOT EXISTS idx_gm_group_sender_epoch
    ON group_messages(group_id, sender_id, epoch DESC);
"""


class SQLiteGroupCacheStore:
    """Thread-safe, async-friendly SQLite WAL store for group messages and patrol states."""

    def __init__(
        self,
        cache_dir: Path,
        db_filename: str = "group_messages.db",
        *,
        max_image_cache_mb: int = 50,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._db_path = self._cache_dir / db_filename
        self._max_image_cache_bytes = max(0, int(max_image_cache_mb)) * 1024 * 1024
        self._lock = threading.Lock()
        self._image_lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def images_dir(self) -> Path:
        return self._cache_dir / "images"

    async def cache_local_image(self, src_path: str) -> str:
        """Copy a local temp image into <cache_dir>/images/YYYY-MM-DD/ so TempDirCleaner won't delete it."""
        return await asyncio.to_thread(self._cache_local_image_sync, src_path)

    def _cache_local_image_sync(self, src_path: str) -> str:
        source = Path(src_path)
        if not source.is_file():
            return ""
        # Already inside our cache directory
        try:
            source.resolve().relative_to(self.images_dir.resolve())
            return str(source)
        except (OSError, ValueError):
            pass

        day_dir = self.images_dir / datetime.now().astimezone().strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        ext = source.suffix.lower()
        if not ext or len(ext) > 8:
            ext = ".img"
        dest = day_dir / f"{uuid.uuid4().hex[:16]}{ext}"
        with self._image_lock:
            shutil.copy2(source, dest)
            # Touch dest mtime to now so FIFO/LRU eviction strictly follows cache arrival order
            now_ts = time.time()
            try:
                import os

                os.utime(dest, (now_ts, now_ts))
            except OSError:
                pass
            if self._max_image_cache_bytes > 0:
                self._enforce_image_cache_quota_unlocked(exclude_path=dest)
        return str(dest)

    def _enforce_image_cache_quota_unlocked(self, *, exclude_path: Path | None = None) -> int:
        """Evict oldest cached image files until total size <= _max_image_cache_bytes."""
        if self._max_image_cache_bytes <= 0 or not self.images_dir.exists():
            return 0
        entries: list[tuple[float, int, Path]] = []
        total_bytes = 0
        exclude_resolved = exclude_path.resolve() if exclude_path is not None else None
        for path in self.images_dir.rglob("*"):
            if not path.is_file():
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            total_bytes += st.st_size
            entries.append((st.st_mtime, st.st_size, path))

        if total_bytes <= self._max_image_cache_bytes:
            return 0

        # Sort oldest first
        entries.sort(key=lambda item: (item[0], str(item[2])))
        evicted = 0
        touched_dirs: set[Path] = set()
        for _mtime, size, path in entries:
            if total_bytes <= self._max_image_cache_bytes:
                break
            if exclude_resolved is not None:
                try:
                    if path.resolve() == exclude_resolved:
                        continue
                except OSError:
                    pass
            try:
                path.unlink()
                total_bytes -= size
                evicted += 1
                touched_dirs.add(path.parent)
            except OSError:
                continue

        # Remove any now-empty date subdirectories
        for d in touched_dirs:
            if d != self.images_dir:
                try:
                    if d.exists() and not any(d.iterdir()):
                        d.rmdir()
                except OSError:
                    pass
        return evicted

    async def get_image_cache_stats(self) -> tuple[int, int]:
        """Return (file_count, total_bytes) under <cache_dir>/images."""
        return await asyncio.to_thread(self._get_image_cache_stats_sync)

    def _get_image_cache_stats_sync(self) -> tuple[int, int]:
        with self._image_lock:
            if not self.images_dir.exists():
                return (0, 0)
            count = 0
            total = 0
            for path in self.images_dir.rglob("*"):
                if path.is_file():
                    try:
                        total += path.stat().st_size
                        count += 1
                    except OSError:
                        continue
            return (count, total)

    def _ensure_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self._db_path),
                timeout=30.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
            self._conn = conn
        return self._conn

    async def initialize(self) -> None:
        await asyncio.to_thread(self._init_sync)

    def _init_sync(self) -> None:
        with self._lock:
            self._ensure_conn()

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)

    def _close_sync(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    async def append_message(
        self,
        msg: CachedMessage,
        *,
        mark_self_as_read: bool = True,
    ) -> tuple[CachedMessage, GroupState]:
        """Atomically insert message and update group_states in a single transaction."""
        return await asyncio.to_thread(
            self._append_message_sync, msg, mark_self_as_read
        )

    def _append_message_sync(
        self,
        msg: CachedMessage,
        mark_self_as_read: bool,
    ) -> tuple[CachedMessage, GroupState]:
        with self._lock:
            conn = self._ensure_conn()
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                row = cur.execute(
                    "SELECT * FROM group_states WHERE group_id = ?",
                    (msg.group_id,),
                ).fetchone()

                if row is None:
                    last_seq = 0
                    last_read_seq = 0
                    last_bot_reply_epoch = 0.0
                    consecutive_bot_turns = 0
                    last_human_epoch = 0.0
                    unread_has_mention = 0
                else:
                    last_seq = int(row["last_seq"])
                    last_read_seq = int(row["last_read_seq"])
                    last_bot_reply_epoch = float(row["last_bot_reply_epoch"])
                    consecutive_bot_turns = int(row["consecutive_bot_turns"])
                    last_human_epoch = float(row["last_human_epoch"])
                    unread_has_mention = int(row["unread_has_mention"])

                next_seq = last_seq + 1
                msg.seq = next_seq

                cur.execute(
                    """
                    INSERT INTO group_messages (
                        group_id, seq, umo, msg_id, sender_id, sender_name,
                        role, is_at_bot, is_wake, reply_to_msg_id,
                        mentions_json, text, media_json, ts, epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg.group_id,
                        next_seq,
                        msg.umo,
                        msg.msg_id,
                        msg.sender_id,
                        msg.sender_name,
                        msg.role,
                        1 if msg.is_at_bot else 0,
                        1 if msg.is_wake else 0,
                        msg.reply_to_msg_id,
                        json.dumps(msg.mentions, ensure_ascii=False),
                        msg.text,
                        json.dumps(msg.media, ensure_ascii=False),
                        msg.ts,
                        float(msg.epoch),
                    ),
                )

                if msg.role == "user":
                    consecutive_bot_turns = 0
                    last_human_epoch = float(msg.epoch)
                    if msg.is_at_bot or msg.is_wake:
                        unread_has_mention = 1
                elif msg.role == "other_bot":
                    if msg.is_at_bot or msg.is_wake:
                        unread_has_mention = 1
                elif msg.role == "self":
                    last_bot_reply_epoch = float(msg.epoch)
                    # If the last non-self message was from another bot (or no human since last bot),
                    # increment consecutive_bot_turns; otherwise reset to 0 on replying to human.
                    prev_non_self = cur.execute(
                        """
                        SELECT role FROM group_messages
                        WHERE group_id = ? AND seq < ? AND role != 'self'
                        ORDER BY seq DESC LIMIT 1
                        """,
                        (msg.group_id, next_seq),
                    ).fetchone()
                    if prev_non_self is not None and prev_non_self["role"] == "other_bot":
                        consecutive_bot_turns += 1
                    else:
                        consecutive_bot_turns = 0
                    if mark_self_as_read:
                        last_read_seq = next_seq
                        unread_has_mention = 0

                cur.execute(
                    """
                    INSERT INTO group_states (
                        group_id, umo, last_seq, last_read_seq,
                        last_message_epoch, last_bot_reply_epoch,
                        consecutive_bot_turns, last_human_epoch, unread_has_mention
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(group_id) DO UPDATE SET
                        umo = excluded.umo,
                        last_seq = excluded.last_seq,
                        last_read_seq = excluded.last_read_seq,
                        last_message_epoch = excluded.last_message_epoch,
                        last_bot_reply_epoch = excluded.last_bot_reply_epoch,
                        consecutive_bot_turns = excluded.consecutive_bot_turns,
                        last_human_epoch = excluded.last_human_epoch,
                        unread_has_mention = excluded.unread_has_mention
                    """,
                    (
                        msg.group_id,
                        msg.umo,
                        next_seq,
                        last_read_seq,
                        float(msg.epoch),
                        last_bot_reply_epoch,
                        consecutive_bot_turns,
                        last_human_epoch,
                        unread_has_mention,
                    ),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

            state = GroupState(
                group_id=msg.group_id,
                umo=msg.umo,
                last_seq=next_seq,
                last_read_seq=last_read_seq,
                last_message_epoch=float(msg.epoch),
                last_bot_reply_epoch=last_bot_reply_epoch,
                consecutive_bot_turns=consecutive_bot_turns,
                last_human_epoch=last_human_epoch,
                unread_has_mention=bool(unread_has_mention),
            )
            return msg, state

    async def get_group_state(self, group_id: str) -> GroupState | None:
        return await asyncio.to_thread(self._get_group_state_sync, str(group_id))

    def _get_group_state_sync(self, group_id: str) -> GroupState | None:
        with self._lock:
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT * FROM group_states WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            return self._row_to_state(row) if row is not None else None

    async def list_groups(self) -> list[GroupState]:
        return await asyncio.to_thread(self._list_groups_sync)

    def _list_groups_sync(self) -> list[GroupState]:
        with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                "SELECT * FROM group_states ORDER BY last_message_epoch DESC, group_id ASC"
            ).fetchall()
            return [self._row_to_state(r) for r in rows]

    async def get_message_by_seq(self, group_id: str, seq: int) -> CachedMessage | None:
        """Fetch a single cached message by (group_id, seq) via the unique index."""
        return await asyncio.to_thread(self._get_message_by_seq_sync, str(group_id), int(seq))

    def _get_message_by_seq_sync(self, group_id: str, seq: int) -> CachedMessage | None:
        with self._lock:
            conn = self._ensure_conn()
            row = conn.execute(
                "SELECT * FROM group_messages WHERE group_id = ? AND seq = ? LIMIT 1",
                (group_id, seq),
            ).fetchone()
            return self._row_to_message(row) if row is not None else None

    async def read_messages(
        self,
        group_id: str,
        *,
        only_unread: bool = True,
        limit: int = 30,
        max_limit: int = 100,
        before_seq: int | None = None,
    ) -> ReadMessagesResult:
        clamped_limit = max(1, min(int(limit), max(1, int(max_limit))))
        return await asyncio.to_thread(
            self._read_messages_sync,
            str(group_id),
            only_unread,
            clamped_limit,
            before_seq,
        )

    def _read_messages_sync(
        self,
        group_id: str,
        only_unread: bool,
        clamped_limit: int,
        before_seq: int | None,
    ) -> ReadMessagesResult:
        with self._lock:
            conn = self._ensure_conn()
            state_row = conn.execute(
                "SELECT last_read_seq FROM group_states WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            last_read_seq = int(state_row["last_read_seq"]) if state_row else 0

            clauses = ["group_id = ?"]
            params: list[Any] = [group_id]
            if only_unread:
                clauses.append("seq > ?")
                params.append(last_read_seq)
            if before_seq is not None:
                clauses.append("seq < ?")
                params.append(int(before_seq))

            where_sql = " AND ".join(clauses)
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM group_messages WHERE {where_sql}",
                params,
            ).fetchone()
            total_matching = int(total_row["cnt"]) if total_row else 0

            # Fetch the latest N matching messages, then return in ascending chronological order.
            rows = conn.execute(
                f"""
                SELECT * FROM group_messages
                WHERE {where_sql}
                ORDER BY seq DESC
                LIMIT ?
                """,
                [*params, clamped_limit],
            ).fetchall()
            rows.reverse()

            messages = [self._row_to_message(r) for r in rows]
            oldest_seq = messages[0].seq if messages else None
            newest_seq = messages[-1].seq if messages else None
            has_more = total_matching > len(messages)
            return ReadMessagesResult(
                group_id=group_id,
                messages=messages,
                total_matching=total_matching,
                applied_limit=clamped_limit,
                has_more=has_more,
                oldest_seq=oldest_seq,
                newest_seq=newest_seq,
                only_unread=only_unread,
            )

    async def has_human_unread(self, group_id: str) -> bool:
        """Check whether unread messages contain at least one real human message."""
        return await asyncio.to_thread(self._has_human_unread_sync, str(group_id))

    def _has_human_unread_sync(self, group_id: str) -> bool:
        with self._lock:
            conn = self._ensure_conn()
            row = conn.execute(
                """
                SELECT 1
                FROM group_messages gm
                JOIN group_states gs ON gm.group_id = gs.group_id
                WHERE gm.group_id = ? AND gm.seq > gs.last_read_seq AND gm.role = 'user'
                LIMIT 1
                """,
                (group_id,),
            ).fetchone()
            return row is not None

    async def mark_read(self, group_id: str, up_to_seq: int | None = None) -> GroupState | None:
        return await asyncio.to_thread(self._mark_read_sync, str(group_id), up_to_seq)

    def _mark_read_sync(self, group_id: str, up_to_seq: int | None) -> GroupState | None:
        with self._lock:
            conn = self._ensure_conn()
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                row = cur.execute(
                    "SELECT * FROM group_states WHERE group_id = ?",
                    (group_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return None
                last_seq = int(row["last_seq"])
                current_read = int(row["last_read_seq"])
                target_seq = last_seq if up_to_seq is None else min(last_seq, max(current_read, int(up_to_seq)))
                unread_mention = 0 if target_seq >= last_seq else int(row["unread_has_mention"])
                cur.execute(
                    """
                    UPDATE group_states
                    SET last_read_seq = ?, unread_has_mention = ?
                    WHERE group_id = ?
                    """,
                    (target_seq, unread_mention, group_id),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            updated = conn.execute(
                "SELECT * FROM group_states WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            return self._row_to_state(updated) if updated is not None else None

    async def reset_group_state(self, group_id: str) -> GroupState | None:
        """Advance cursor to latest and reset consecutive_bot_turns & cooldown."""
        return await asyncio.to_thread(self._reset_group_state_sync, str(group_id))

    def _reset_group_state_sync(self, group_id: str) -> GroupState | None:
        with self._lock:
            conn = self._ensure_conn()
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                row = cur.execute(
                    "SELECT * FROM group_states WHERE group_id = ?",
                    (group_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return None
                cur.execute(
                    """
                    UPDATE group_states
                    SET last_read_seq = last_seq,
                        consecutive_bot_turns = 0,
                        last_bot_reply_epoch = 0,
                        unread_has_mention = 0
                    WHERE group_id = ?
                    """,
                    (group_id,),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            updated = conn.execute(
                "SELECT * FROM group_states WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            return self._row_to_state(updated) if updated is not None else None

    async def cleanup_expired(self, retention_days: int, *, now_epoch: float | None = None) -> int:
        now_ts = now_epoch if now_epoch is not None else time.time()
        days = max(1, int(retention_days))
        cutoff = now_ts - days * 86400
        return await asyncio.to_thread(self._cleanup_expired_sync, cutoff, now_ts, days)

    def _cleanup_expired_sync(self, cutoff_epoch: float, now_ts: float, retention_days: int) -> int:
        with self._lock:
            conn = self._ensure_conn()
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                cur.execute("DELETE FROM group_messages WHERE epoch < ?", (cutoff_epoch,))
                deleted = cur.rowcount if cur.rowcount is not None else 0
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            if deleted > 0:
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except sqlite3.OperationalError:
                    pass

        # Clean expired cached image date directories and enforce max byte quota
        with self._image_lock:
            if self.images_dir.exists():
                cutoff_date = (datetime.fromtimestamp(now_ts) - timedelta(days=retention_days)).date()
                for child in self.images_dir.iterdir():
                    if not child.is_dir():
                        continue
                    try:
                        dir_date = datetime.strptime(child.name, "%Y-%m-%d").date()
                    except ValueError:
                        continue
                    if dir_date < cutoff_date:
                        shutil.rmtree(child, ignore_errors=True)
            if self._max_image_cache_bytes > 0:
                self._enforce_image_cache_quota_unlocked()
        return deleted

    async def list_indexes(self) -> list[str]:
        return await asyncio.to_thread(self._list_indexes_sync)

    def _list_indexes_sync(self) -> list[str]:
        with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'group_messages'"
            ).fetchall()
            return sorted(str(r["name"]) for r in rows)

    @staticmethod
    def _row_to_state(row: sqlite3.Row) -> GroupState:
        return GroupState(
            group_id=str(row["group_id"]),
            umo=str(row["umo"]),
            last_seq=int(row["last_seq"]),
            last_read_seq=int(row["last_read_seq"]),
            last_message_epoch=float(row["last_message_epoch"]),
            last_bot_reply_epoch=float(row["last_bot_reply_epoch"]),
            consecutive_bot_turns=int(row["consecutive_bot_turns"]),
            last_human_epoch=float(row["last_human_epoch"]),
            unread_has_mention=bool(row["unread_has_mention"]),
        )

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> CachedMessage:
        try:
            mentions = json.loads(row["mentions_json"]) if row["mentions_json"] else []
        except json.JSONDecodeError:
            mentions = []
        try:
            media = json.loads(row["media_json"]) if row["media_json"] else []
        except json.JSONDecodeError:
            media = []
        return CachedMessage(
            group_id=str(row["group_id"]),
            umo=str(row["umo"]),
            sender_id=str(row["sender_id"]),
            sender_name=str(row["sender_name"]),
            role=str(row["role"]),
            text=str(row["text"]),
            ts=str(row["ts"]),
            epoch=float(row["epoch"]),
            seq=int(row["seq"]),
            msg_id=str(row["msg_id"]),
            is_at_bot=bool(row["is_at_bot"]),
            is_wake=bool(row["is_wake"]),
            reply_to_msg_id=str(row["reply_to_msg_id"]),
            mentions=mentions if isinstance(mentions, list) else [],
            media=media if isinstance(media, list) else [],
        )
