"""Tests for SQLite (WAL) group message cache store, indexes, and item/char limits."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from astrbot_better_response.storage.cache_store import SQLiteGroupCacheStore
from astrbot_better_response.storage.models import CachedMessage


def _make_msg(
    group_id: str,
    sender_id: str,
    text: str,
    *,
    role: str = "user",
    epoch: float = 1700000000.0,
    msg_id: str = "",
    is_at_bot: bool = False,
) -> CachedMessage:
    return CachedMessage(
        group_id=group_id,
        umo=f"default:GroupMessage:{group_id}",
        sender_id=sender_id,
        sender_name=f"User{sender_id}",
        role=role,
        text=text,
        ts="2026-12-24T18:00:00+08:00",
        epoch=epoch,
        msg_id=msg_id,
        is_at_bot=is_at_bot,
    )


def test_sqlite_wal_and_future_sender_indexes(tmp_path: Path) -> None:
    async def _run() -> None:
        store = SQLiteGroupCacheStore(tmp_path / "group_cache")
        await store.initialize()
        try:
            indexes = await store.list_indexes()
            assert "idx_gm_group_seq" in indexes
            assert "idx_gm_epoch" in indexes
            assert "idx_gm_sender_epoch" in indexes
            assert "idx_gm_group_sender_epoch" in indexes

            # Verify WAL journal mode directly
            conn = sqlite3.connect(str(store.db_path))
            try:
                mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                assert str(mode).lower() == "wal"
            finally:
                conn.close()
        finally:
            await store.close()

    asyncio.run(_run())


def test_append_read_pagination_clamping_and_char_cap(tmp_path: Path) -> None:
    async def _run() -> None:
        store = SQLiteGroupCacheStore(tmp_path / "cache")
        await store.initialize()
        try:
            # Concurrent writes across two groups
            tasks = [
                store.append_message(_make_msg("100", str(i), f"消息内容-{i}", epoch=1000.0 + i, msg_id=f"m{i}"))
                for i in range(1, 26)
            ]
            tasks.append(
                store.append_message(_make_msg("200", "99", "二群消息", epoch=2000.0))
            )
            await asyncio.gather(*tasks)

            st_100 = await store.get_group_state("100")
            assert st_100 is not None
            assert st_100.last_seq == 25
            assert st_100.unread_count == 25

            # Hard clamp: request limit=500 with max_limit=10 -> must return only 10 latest
            res = await store.read_messages("100", only_unread=True, limit=500, max_limit=10)
            assert res.applied_limit == 10
            assert res.total_matching == 25
            assert len(res.messages) == 10
            assert res.has_more is True
            assert [m.seq for m in res.messages] == list(range(16, 26))

            # Pagination via before_seq
            page2 = await store.read_messages(
                "100", only_unread=False, limit=10, max_limit=10, before_seq=res.oldest_seq
            )
            assert len(page2.messages) == 10
            assert [m.seq for m in page2.messages] == list(range(6, 16))
            assert page2.has_more is True

            # Char cap prioritizes newest messages
            rendered = res.format_for_llm(max_chars=420)
            assert "has_more=true" in rendered
            assert "触发字符上限(420)" in rendered
            assert f"seq=#{res.newest_seq}" in rendered

            # Mark read up to seq=20 -> 5 unread remain
            updated_st = await store.mark_read("100", up_to_seq=20)
            assert updated_st is not None
            assert updated_st.unread_count == 5

            unread_res = await store.read_messages("100", only_unread=True, limit=30, max_limit=100)
            assert len(unread_res.messages) == 5
            assert unread_res.has_more is False
        finally:
            await store.close()

    asyncio.run(_run())


def test_bot_turns_tracking_and_cleanup_expired(tmp_path: Path) -> None:
    async def _run() -> None:
        store = SQLiteGroupCacheStore(tmp_path / "cache")
        await store.initialize()
        try:
            # Other bot speaks, then self replies -> consecutive_bot_turns becomes 1
            await store.append_message(_make_msg("100", "bot2", "你好呀", role="other_bot", epoch=100.0))
            assert await store.has_human_unread("100") is False

            _, st = await store.append_message(_make_msg("100", "bot1", "你好！", role="self", epoch=101.0))
            assert st.consecutive_bot_turns == 1
            assert st.unread_count == 0

            # Another exchange -> consecutive_bot_turns becomes 2
            await store.append_message(_make_msg("100", "bot2", "今天天气不错", role="other_bot", epoch=102.0))
            _, st = await store.append_message(_make_msg("100", "bot1", "确实不错", role="self", epoch=103.0))
            assert st.consecutive_bot_turns == 2

            # Real human speaks -> resets consecutive_bot_turns to 0
            _, st = await store.append_message(_make_msg("100", "u1", "你们别聊了", role="user", epoch=1000000.0))
            assert st.consecutive_bot_turns == 0
            assert await store.has_human_unread("100") is True

            # Cleanup messages older than 7 days relative to epoch=1000000.0
            deleted = await store.cleanup_expired(retention_days=7, now_epoch=1000000.0)
            assert deleted == 4

            remaining = await store.read_messages("100", only_unread=False, limit=50, max_limit=50)
            assert len(remaining.messages) == 1
            assert remaining.messages[0].text == "你们别聊了"
        finally:
            await store.close()

    asyncio.run(_run())


def test_cache_local_image_and_expired_image_dir_cleanup(tmp_path: Path) -> None:
    async def _run() -> None:
        store = SQLiteGroupCacheStore(tmp_path / "cache")
        await store.initialize()
        try:
            src_img = tmp_path / "temp_pic.png"
            src_img.write_bytes(b"\x89PNG\r\n\x1a\nfake")

            cached_path = await store.cache_local_image(str(src_img))
            assert cached_path
            assert Path(cached_path).is_file()
            assert Path(cached_path).read_bytes() == b"\x89PNG\r\n\x1a\nfake"

            # Create an expired date folder under images/
            old_dir = store.images_dir / "2020-01-01"
            old_dir.mkdir(parents=True, exist_ok=True)
            (old_dir / "old.png").write_bytes(b"old")

            await store.cleanup_expired(retention_days=7)
            assert not old_dir.exists()
            assert Path(cached_path).is_file()
        finally:
            await store.close()

    asyncio.run(_run())


def test_image_cache_max_size_evicts_oldest_first(tmp_path: Path) -> None:
    import os

    async def _run() -> None:
        store = SQLiteGroupCacheStore(tmp_path / "cache", max_image_cache_mb=1)
        # Use a tiny 250-byte quota to verify oldest-first eviction deterministically
        store._max_image_cache_bytes = 250
        await store.initialize()
        try:
            src1 = tmp_path / "p1.png"
            src2 = tmp_path / "p2.png"
            src3 = tmp_path / "p3.png"
            src1.write_bytes(b"1" * 100)
            src2.write_bytes(b"2" * 100)
            src3.write_bytes(b"3" * 100)

            p1 = Path(await store.cache_local_image(str(src1)))
            os.utime(p1, (1000.0, 1000.0))
            p2 = Path(await store.cache_local_image(str(src2)))
            os.utime(p2, (2000.0, 2000.0))
            assert p1.exists() and p2.exists()

            # 3rd image pushes total to 300 > 250 -> oldest p1 must be evicted
            p3 = Path(await store.cache_local_image(str(src3)))
            assert not p1.exists()
            assert p2.exists() and p3.exists()

            cnt, total = await store.get_image_cache_stats()
            assert cnt == 2
            assert total == 200
        finally:
            await store.close()

    asyncio.run(_run())
