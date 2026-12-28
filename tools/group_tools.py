"""Toolified group cache inspection and selective message sending for AstrBot 4.30.0."""

from __future__ import annotations

import asyncio
import base64
import io
import mimetypes
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..core.config_manager import EffectiveGroupConfig, GroupConfigManager
from ..core.debug_logger import PluginDebugLogger
from ..core.guard import can_send_in_turn
from ..storage.cache_store import SQLiteGroupCacheStore
from ..storage.models import CachedMessage

try:
    from mcp.types import CallToolResult, ImageContent, TextContent
except Exception:  # pragma: no cover - local unit test fallback without mcp installed
    @dataclass
    class TextContent:  # type: ignore[no-redef]
        type: str = "text"
        text: str = ""

    @dataclass
    class ImageContent:  # type: ignore[no-redef]
        type: str = "image"
        data: str = ""
        mimeType: str = "image/jpeg"

    @dataclass
    class CallToolResult:  # type: ignore[no-redef]
        content: list[Any] = field(default_factory=list)

try:
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from astrbot.core.message import components as Comp
    from astrbot.core.message.message_event_result import MessageChain
except Exception:  # pragma: no cover - local unit test fallback without astrbot installed
    @dataclass
    class FunctionTool:  # type: ignore[no-redef]
        name: str
        description: str
        parameters: dict[str, Any]
        handler: Callable[..., Awaitable[str | None]] | None = None
        handler_module_path: str | None = None
        active: bool = True

    @dataclass
    class ToolSet:  # type: ignore[no-redef]
        tools: list[Any] = field(default_factory=list)

        def add_tool(self, tool: Any) -> None:
            for idx, existing in enumerate(self.tools):
                if existing.name == tool.name:
                    self.tools[idx] = tool
                    return
            self.tools.append(tool)

        def get_tool(self, name: str) -> Any | None:
            for tool in self.tools:
                if tool.name == name:
                    return tool
            return None

    class _FallbackComp:
        @dataclass
        class Reply:
            id: str

        @dataclass
        class At:
            qq: str

        @dataclass
        class Plain:
            text: str

    Comp = _FallbackComp  # type: ignore[assignment]

    @dataclass
    class MessageChain:  # type: ignore[no-redef]
        chain: list[Any] = field(default_factory=list)


@dataclass(slots=True)
class PatrolTurnTracker:
    """Tracks tool actions and sent messages within a single autonomous patrol turn."""

    target_group_id: str
    trace_id: str
    sent_messages: list[str] = field(default_factory=list)
    skipped: bool = False
    skip_reason: str = ""
    read_calls: int = 0
    viewed_images: int = 0
    read_summary_lines: list[str] = field(default_factory=list)
    tool_events: list[dict[str, Any]] = field(default_factory=list)


def _detect_image_mime(raw_bytes: bytes, path_hint: str = "") -> str:
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw_bytes.startswith(b"RIFF") and len(raw_bytes) >= 12 and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    guessed, _ = mimetypes.guess_type(path_hint)
    if guessed and guessed.startswith("image/"):
        return guessed
    return "image/jpeg"


def _load_image_as_base64_sync(
    local_path: str,
    remote_url: str,
    *,
    max_edge: int = 1280,
    max_bytes: int = 8 * 1024 * 1024,
) -> tuple[str, str, int]:
    """Read cached local image (or fallback URL), resize large/GIF images, return (b64, mime, byte_len)."""
    raw_bytes = b""
    source_hint = ""
    if local_path:
        p = Path(local_path)
        if p.is_file():
            size = p.stat().st_size
            if size > max_bytes:
                raise ValueError(f"图片文件过大 ({round(size / (1024 * 1024), 2)}MB)，超过单张上限")
            raw_bytes = p.read_bytes()
            source_hint = str(p)

    if not raw_bytes and remote_url and remote_url.startswith(("http://", "https://")):
        req = urllib.request.Request(remote_url, headers={"User-Agent": "AstrBot-BetterResponse/0.1"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            chunk = resp.read(max_bytes + 1)
            if len(chunk) > max_bytes:
                raise ValueError("远程图片体积超过上限")
            raw_bytes = chunk
            source_hint = remote_url

    if not raw_bytes:
        raise FileNotFoundError("本地图片缓存已过期或不存在，且无可用远程图片链接")

    mime = _detect_image_mime(raw_bytes, source_hint)
    out_bytes = raw_bytes
    try:
        from PIL import Image as PILImage

        with PILImage.open(io.BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            width, height = img.size
            needs_resize = max(width, height) > max_edge
            is_gif = fmt == "GIF"
            if is_gif or needs_resize:
                if is_gif:
                    img.seek(0)
                if needs_resize:
                    img.thumbnail((max_edge, max_edge))
                buf = io.BytesIO()
                if fmt == "PNG" and img.mode in ("RGBA", "LA"):
                    img.save(buf, format="PNG", optimize=True)
                    mime = "image/png"
                else:
                    if img.mode != "RGB":
                        img = img.convert("RGB")
                    img.save(buf, format="JPEG", quality=85, optimize=True)
                    mime = "image/jpeg"
                out_bytes = buf.getvalue()
    except Exception:
        # Pillow not installed or lightweight mock bytes in tests: keep original bytes & detected MIME
        pass

    return base64.b64encode(out_bytes).decode("ascii"), mime, len(out_bytes)


def _resolve_event_group_and_trace(
    event: Any,
    *,
    default_group_id: str = "",
    default_trace_id: str | None = None,
) -> tuple[str, str | None]:
    group_id = str(default_group_id or "").strip()
    trace_id = default_trace_id
    if event is None:
        return group_id, trace_id
    if not group_id and hasattr(event, "get_group_id"):
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
    if hasattr(event, "get_extra"):
        if not group_id:
            direct_gid = event.get_extra("_br_direct_group_id")
            if direct_gid:
                group_id = str(direct_gid).strip()
        meta = event.get_extra("agent_metadata", {})
        if isinstance(meta, dict):
            if not group_id and meta.get("br_group_id"):
                group_id = str(meta["br_group_id"]).strip()
            if not trace_id and meta.get("br_trace_id"):
                trace_id = str(meta["br_trace_id"])
        if not trace_id:
            tid = event.get_extra("_br_trace_id")
            if tid:
                trace_id = str(tid)
    if not group_id:
        session = getattr(event, "session", None)
        if session is not None and getattr(session, "session_id", None):
            group_id = str(session.session_id).split("_")[-1].strip()
    return group_id, trace_id


def build_view_group_image_tool(
    *,
    cache_store: SQLiteGroupCacheStore,
    config_manager: GroupConfigManager,
    debug_logger: PluginDebugLogger,
    default_group_id: str = "",
    tracker: PatrolTurnTracker | None = None,
) -> FunctionTool:
    """Create a tool allowing the LLM to inspect a cached group image on demand."""

    async def view_group_image(
        event: Any,
        seq: int,
        group_id: str = "",
        image_index: int = 1,
    ) -> Any:
        t0 = time.monotonic()
        fallback_gid, trace_id = _resolve_event_group_and_trace(
            event,
            default_group_id=default_group_id,
            default_trace_id=tracker.trace_id if tracker is not None else None,
        )
        gid = str(group_id or fallback_gid).strip()
        if not gid:
            return "查看图片失败：无法确定目标群号，请传入 group_id。"
        if not config_manager.is_group_allowed(gid):
            return f"拒绝访问：群 {gid} 不在允许接管范围内。"

        gcfg = config_manager.get_group_config(gid)
        max_views = gcfg.patrol_max_images
        if tracker is not None:
            used_views = tracker.viewed_images
        elif event is not None and hasattr(event, "get_extra"):
            used_views = int(event.get_extra("_br_viewed_images", 0) or 0)
        else:
            used_views = 0

        if max_views > 0 and used_views >= max_views:
            debug_logger.debug(
                "tool_call",
                f"view_group_image 达到单轮上限 ({used_views}/{max_views})，已拦截",
                group_id=gid,
                trace_id=trace_id,
                payload={"seq": seq, "image_index": image_index},
            )
            return f"本轮已查看 {used_views} 张图片，达到单轮上限（{max_views} 张），请基于已有信息决策。"

        try:
            seq_int = int(seq)
            idx_int = max(1, int(image_index))
        except (TypeError, ValueError):
            return "查看图片失败：seq 和 image_index 必须为正整数。"

        msg = await cache_store.get_message_by_seq(gid, seq_int)
        if msg is None:
            return f"未找到群 {gid} 的消息 seq=#{seq_int}。"

        images = [
            item for item in msg.media if str(item.get("type", "")).lower() == "image"
        ]
        if not images:
            return f"群 {gid} 的消息 seq=#{seq_int} 不包含图片。"
        if idx_int > len(images):
            return f"消息 seq=#{seq_int} 仅包含 {len(images)} 张图片，请传入 1~{len(images)} 之间的 image_index。"

        chosen = images[idx_int - 1]
        local_path = str(chosen.get("path", "") or "").strip()
        remote_url = str(chosen.get("url", "") or "").strip()
        try:
            b64_data, mime_type, byte_len = await asyncio.to_thread(
                _load_image_as_base64_sync,
                local_path,
                remote_url,
            )
        except Exception as exc:
            debug_logger.debug(
                "tool_call",
                f"view_group_image 加载失败 seq=#{seq_int}: {exc}",
                group_id=gid,
                trace_id=trace_id,
                payload={"seq": seq_int, "image_index": idx_int, "error": str(exc)},
            )
            return f"无法加载消息 seq=#{seq_int} 的图片：{exc}"

        if tracker is not None:
            tracker.viewed_images += 1
        elif event is not None and hasattr(event, "set_extra"):
            event.set_extra("_br_viewed_images", used_views + 1)

        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        if tracker is not None:
            tracker.tool_events.append(
                {
                    "tool": "view_group_image",
                    "group_id": gid,
                    "seq": seq_int,
                    "image_index": idx_int,
                    "bytes": byte_len,
                    "mime": mime_type,
                    "elapsed_ms": elapsed_ms,
                }
            )
        debug_logger.debug(
            "tool_call",
            f"view_group_image 已按需加载原图 seq=#{seq_int} ({idx_int}/{len(images)}, {byte_len}B, {mime_type}, {elapsed_ms}ms)",
            group_id=gid,
            trace_id=trace_id,
            payload={
                "seq": seq_int,
                "image_index": idx_int,
                "sender": f"{msg.sender_name}({msg.sender_id})",
                "mime": mime_type,
                "bytes": byte_len,
            },
        )
        caption_note = f"（附文：{msg.text[:120]}）" if msg.text else "（无配文纯图）"
        return CallToolResult(
            content=[
                TextContent(
                    type="text",
                    text=(
                        f"已加载群 {gid} 消息 seq=#{seq_int}（发送者：{msg.sender_name}，时间：{msg.ts}）"
                        f"的第 {idx_int}/{len(images)} 张原图{caption_note}。"
                        "看完后请结合群聊语境自主决定是否回复，如无需回复仍可调用 skip_reply。"
                    ),
                ),
                ImageContent(
                    type="image",
                    data=b64_data,
                    mimeType=mime_type,
                ),
            ]
        )

    gid_hint = f"不填默认当前群 {default_group_id}。" if default_group_id else "不填默认当前群聊。"
    return FunctionTool(
        name="view_group_image",
        description=(
            "按需查看群聊缓存中某条消息的原图（通过消息序号 seq 定位）。"
            "仅当你自主判断确实需要看图（例如群友在文字中讨论/询问这张图、或者你认为值得确认内容）时才调用；"
            "如果只是群友随手发的无配文表情包或无关图片、无需参与讨论，不必调用本工具，可直接跳过。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "seq": {
                    "type": "integer",
                    "description": "包含图片的消息序号，例如记录中标为 seq=#663 则传 663。",
                    "minimum": 1,
                },
                "group_id": {
                    "type": "string",
                    "description": f"可选，目标群号，{gid_hint}",
                },
                "image_index": {
                    "type": "integer",
                    "description": "可选，同一条消息有多张图片时指定查看第几张（从 1 开始，默认 1）。",
                    "minimum": 1,
                },
            },
            "required": ["seq"],
        },
        handler=view_group_image,
        handler_module_path=__name__,
    )


def build_patrol_toolset(
    *,
    context: Any,
    cache_store: SQLiteGroupCacheStore,
    config_manager: GroupConfigManager,
    debug_logger: PluginDebugLogger,
    tracker: PatrolTurnTracker,
    target_group_id: str,
    target_umo: str,
    has_human_unread: bool,
    bot_self_id: str = "bot",
    bot_self_name: str = "bot",
    extra_tools: list[Any] | None = None,
    enable_view_image_tool: bool = False,
) -> ToolSet:
    """Create a turn-scoped ToolSet with cache-read, send-message, and skip tools."""

    def _resolve_group_cfg(gid: str) -> EffectiveGroupConfig:
        return config_manager.get_group_config(gid)

    async def list_group_caches(event: Any) -> str:
        t0 = time.monotonic()
        states = await cache_store.list_groups()
        now = time.time()
        lines: list[str] = []
        for st in states:
            if not config_manager.is_group_allowed(st.group_id):
                continue
            gcfg = _resolve_group_cfg(st.group_id)
            since_msg = f"{int(now - st.last_message_epoch)}s前" if st.last_message_epoch > 0 else "无"
            since_reply = (
                f"{int(now - st.last_bot_reply_epoch)}s前" if st.last_bot_reply_epoch > 0 else "从未"
            )
            lines.append(
                f"- 群 {st.group_id}: 未读={st.unread_count}, 有@={st.unread_has_mention}, "
                f"最新消息={since_msg}, 上次发言={since_reply}, 连续Bot轮数={st.consecutive_bot_turns}, "
                f"巡检={'开' if gcfg.patrol_enabled else '关'}, 默认读取上限={gcfg.default_read_limit}/{gcfg.max_read_limit}"
            )
        output = "当前已缓存群聊列表：\n" + "\n".join(lines) if lines else "当前缓存目录中暂无任何群聊记录。"
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        tracker.tool_events.append({"tool": "list_group_caches", "elapsed_ms": elapsed_ms})
        debug_logger.debug(
            "tool_call",
            f"list_group_caches 完成 ({elapsed_ms}ms)",
            group_id=target_group_id,
            trace_id=tracker.trace_id,
            payload={"groups_returned": len(lines)},
        )
        return output

    async def read_group_messages(
        event: Any,
        group_id: str = "",
        limit: int | None = None,
        only_unread: bool = True,
        before_seq: int | None = None,
    ) -> str:
        t0 = time.monotonic()
        gid = str(group_id or target_group_id).strip()
        if not gid:
            return "错误：未指定 group_id。"
        if not config_manager.is_group_allowed(gid):
            return f"拒绝访问：群 {gid} 不在允许接管范围内。"

        gcfg = _resolve_group_cfg(gid)
        requested_limit = gcfg.default_read_limit if limit is None else int(limit)
        read_res = await cache_store.read_messages(
            gid,
            only_unread=bool(only_unread),
            limit=requested_limit,
            max_limit=gcfg.max_read_limit,
            before_seq=int(before_seq) if before_seq is not None else None,
        )
        formatted = read_res.format_for_llm(max_chars=gcfg.max_read_chars)
        tracker.read_calls += 1
        if read_res.messages and not tracker.read_summary_lines:
            # Keep a compact recent snippet in case bot speaks and we sync to native conversation
            for msg in read_res.messages[-10:]:
                tracker.read_summary_lines.append(msg.format_line())

        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        tracker.tool_events.append(
            {
                "tool": "read_group_messages",
                "group_id": gid,
                "requested_limit": requested_limit,
                "applied_limit": read_res.applied_limit,
                "returned": len(read_res.messages),
                "total_matching": read_res.total_matching,
                "elapsed_ms": elapsed_ms,
            }
        )
        debug_logger.debug(
            "tool_call",
            f"read_group_messages(group={gid}, req_limit={requested_limit}, clamped={read_res.applied_limit}) -> {len(read_res.messages)}/{read_res.total_matching} ({elapsed_ms}ms)",
            group_id=gid,
            trace_id=tracker.trace_id,
            payload={
                "only_unread": bool(only_unread),
                "before_seq": before_seq,
                "oldest_seq": read_res.oldest_seq,
                "newest_seq": read_res.newest_seq,
                "has_more": read_res.has_more,
                "preview": formatted[:600],
            },
            is_prompt_payload=True,
        )
        return formatted

    async def send_group_message(
        event: Any,
        group_id: str = "",
        text: str = "",
        reply_to_msg_id: str = "",
        at_user_id: str = "",
    ) -> str:
        t0 = time.monotonic()
        gid = str(group_id or target_group_id).strip()
        content = str(text or "").strip()
        if not gid:
            return "发送失败：未指定 group_id。"
        if not content:
            return "发送失败：text 不能为空。"
        if not config_manager.is_group_allowed(gid):
            return f"发送拦截：群 {gid} 不在允许范围内。"

        gcfg = _resolve_group_cfg(gid)
        state = await cache_store.get_group_state(gid)
        decision = can_send_in_turn(
            state,
            len(tracker.sent_messages),
            gcfg,
            has_human_unread=has_human_unread,
        )
        if not decision.allowed:
            debug_logger.debug(
                "tool_call",
                f"send_group_message 被护栏拦截: {decision.reason}",
                group_id=gid,
                trace_id=tracker.trace_id,
                payload={"text": content[:200], "reason": decision.reason},
            )
            return f"发送被拦截（{decision.reason}），请勿继续发言。"

        umo = state.umo if state is not None and state.umo else (target_umo if gid == target_group_id else "")
        if not umo:
            return f"发送失败：找不到群 {gid} 的会话标识 (umo)。"

        chain_items: list[Any] = []
        reply_id = str(reply_to_msg_id or "").strip()
        at_uid = str(at_user_id or "").strip()
        if reply_id:
            chain_items.append(Comp.Reply(id=reply_id))
        if at_uid:
            chain_items.append(Comp.At(qq=at_uid))
        chain_items.append(Comp.Plain(content))

        try:
            await context.send_message(umo, MessageChain(chain=chain_items))
        except Exception as exc:
            debug_logger.error(
                "tool_call",
                f"send_group_message 发送异常: {exc}",
                group_id=gid,
                trace_id=tracker.trace_id,
                exc=exc,
            )
            return f"发送失败：{exc}"

        now_dt = datetime.now().astimezone()
        self_msg = CachedMessage(
            group_id=gid,
            umo=umo,
            sender_id=bot_self_id,
            sender_name=bot_self_name,
            role="self",
            text=content,
            ts=now_dt.isoformat(timespec="seconds"),
            epoch=now_dt.timestamp(),
            reply_to_msg_id=reply_id,
            mentions=[at_uid] if at_uid else [],
        )
        await cache_store.append_message(self_msg, mark_self_as_read=True)
        tracker.sent_messages.append(content)
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        tracker.tool_events.append(
            {
                "tool": "send_group_message",
                "group_id": gid,
                "reply_to_msg_id": reply_id,
                "at_user_id": at_uid,
                "len": len(content),
                "elapsed_ms": elapsed_ms,
            }
        )
        debug_logger.debug(
            "tool_call",
            f"send_group_message 成功 (seq=#{self_msg.seq}, {elapsed_ms}ms)",
            group_id=gid,
            trace_id=tracker.trace_id,
            payload={
                "reply_to_msg_id": reply_id,
                "at_user_id": at_uid,
                "text": content,
            },
            is_prompt_payload=True,
        )
        return f"发送成功（已发出第 {len(tracker.sent_messages)} 条消息，seq=#{self_msg.seq}）。"

    async def skip_reply(event: Any, group_id: str = "", reason: str = "") -> str:
        gid = str(group_id or target_group_id).strip()
        tracker.skipped = True
        tracker.skip_reason = str(reason or "").strip() or "LLM 自主选择保持沉默"
        tracker.tool_events.append(
            {"tool": "skip_reply", "group_id": gid, "reason": tracker.skip_reason}
        )
        debug_logger.debug(
            "tool_call",
            f"skip_reply(group={gid}): {tracker.skip_reason}",
            group_id=gid,
            trace_id=tracker.trace_id,
        )
        return "已记录保持沉默决定，不会向群内发送任何消息。"

    toolset = ToolSet()
    toolset.add_tool(
        FunctionTool(
            name="list_group_caches",
            description="列出已缓存的 QQ 群列表及各群未读消息数、最近发言时间与防循环状态。",
            parameters={
                "type": "object",
                "properties": {},
                "required": [],
            },
            handler=list_group_caches,
            handler_module_path=__name__,
        )
    )
    toolset.add_tool(
        FunctionTool(
            name="read_group_messages",
            description=(
                "读取指定 QQ 群的 SQLite 聊天缓存记录。默认读取未读消息，并受该群配置的条目上限约束；"
                "若返回 has_more=true，可传入 before_seq 与 only_unread=false 向前翻页。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "group_id": {
                        "type": "string",
                        "description": f"要查看的群号，不填默认当前巡检群 {target_group_id}。",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "单次读取条数上限（可选，超限时会自动钳位到该群配置的最大条数）。",
                        "minimum": 1,
                    },
                    "only_unread": {
                        "type": "boolean",
                        "description": "true 仅查看未读消息（默认）；false 查看包含已读在内的历史消息。",
                    },
                    "before_seq": {
                        "type": "integer",
                        "description": "可选，仅读取 seq 小于该值的更早消息，用于翻页。",
                        "minimum": 1,
                    },
                },
                "required": [],
            },
            handler=read_group_messages,
            handler_module_path=__name__,
        )
    )
    toolset.add_tool(
        FunctionTool(
            name="send_group_message",
            description=(
                "向指定 QQ 群发送一条消息。只有在你自主判断确实值得发言时才调用本工具；"
                "可以按需引用特定消息 (reply_to_msg_id) 或 @ 特定成员 (at_user_id)。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "group_id": {
                        "type": "string",
                        "description": f"目标群号，默认当前群 {target_group_id}。",
                    },
                    "text": {
                        "type": "string",
                        "description": "要发送到群里的消息文本内容。",
                    },
                    "reply_to_msg_id": {
                        "type": "string",
                        "description": "可选，引用回复某条历史消息时的 msg_id（从 read_group_messages 返回中获取）。",
                    },
                    "at_user_id": {
                        "type": "string",
                        "description": "可选，需要 @ 的群成员 QQ 号。",
                    },
                },
                "required": ["text"],
            },
            handler=send_group_message,
            handler_module_path=__name__,
        )
    )
    toolset.add_tool(
        FunctionTool(
            name="skip_reply",
            description="当你查看群聊缓存后决定本轮保持沉默、不发言时调用此工具并简要说明原因。",
            parameters={
                "type": "object",
                "properties": {
                    "group_id": {
                        "type": "string",
                        "description": f"目标群号，默认当前群 {target_group_id}。",
                    },
                    "reason": {
                        "type": "string",
                        "description": "选择不发言的简短理由（仅记入内部日志，不会发给群友）。",
                    },
                },
                "required": [],
            },
            handler=skip_reply,
            handler_module_path=__name__,
        )
    )

    if enable_view_image_tool:
        toolset.add_tool(
            build_view_group_image_tool(
                cache_store=cache_store,
                config_manager=config_manager,
                debug_logger=debug_logger,
                default_group_id=target_group_id,
                tracker=tracker,
            )
        )

    if extra_tools:
        reserved = {
            "list_group_caches",
            "read_group_messages",
            "send_group_message",
            "skip_reply",
            "view_group_image",
        }
        for tool in extra_tools:
            if getattr(tool, "name", None) and tool.name not in reserved and getattr(tool, "active", True):
                toolset.add_tool(tool)

    return toolset


def build_direct_skip_reply_tool(
    *,
    cache_store: SQLiteGroupCacheStore,
    debug_logger: PluginDebugLogger,
    noreply_token: str = "<NOREPLY>",
) -> FunctionTool:
    """Create a request-scoped skip_reply tool for direct @Bot/wake-word turns."""

    async def skip_reply(event: Any, reason: str = "") -> str:
        clean_reason = str(reason or "").strip() or "LLM 自主选择跳过本轮回复"
        group_id = ""
        trace_id = None
        if event is not None:
            if hasattr(event, "get_group_id"):
                group_id = str(event.get_group_id() or "").strip()
            if not group_id and hasattr(event, "get_extra"):
                meta = event.get_extra("agent_metadata", {})
                if isinstance(meta, dict) and meta.get("br_group_id"):
                    group_id = str(meta["br_group_id"]).strip()
            if not group_id:
                session = getattr(event, "session", None)
                if session is not None and getattr(session, "session_id", None):
                    group_id = str(session.session_id).split("_")[-1].strip()
            if hasattr(event, "set_extra"):
                event.set_extra("_br_noreply", True)
                event.set_extra("_br_skip_reason", clean_reason)
            if hasattr(event, "get_extra"):
                trace_id = event.get_extra("_br_trace_id")
                if not trace_id:
                    meta = event.get_extra("agent_metadata", {})
                    if isinstance(meta, dict):
                        trace_id = meta.get("br_trace_id")
                cached_seq = event.get_extra("_br_cached_seq")
                if cached_seq is None:
                    meta = event.get_extra("agent_metadata", {})
                    if isinstance(meta, dict):
                        cached_seq = meta.get("br_snapshot_seq")
                if group_id and cached_seq is not None:
                    try:
                        await cache_store.mark_read(group_id, up_to_seq=int(cached_seq))
                    except Exception:
                        pass

        debug_logger.debug(
            "tool_call",
            f"直接唤醒调用 skip_reply 工具，已标记本轮静默: {clean_reason}",
            group_id=group_id or None,
            trace_id=trace_id,
            payload={"reason": clean_reason},
        )
        return (
            f"已记录跳过本轮回复（原因：{clean_reason}）。"
            f"系统已拦截发送，请直接输出 {noreply_token} 结束本轮，不要输出其他回复内容。"
        )

    return FunctionTool(
        name="skip_reply",
        description=(
            "决定跳过本轮群聊回复、保持沉默时调用。调用后本轮不会向 QQ 群发送任何消息，"
            "适用于对话已结束、无需接话或避免与其他 Bot 无限循环客套的场景。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "可选，简要说明跳过本轮回复的原因（仅记录在内部日志，不会发给群友）。",
                },
            },
            "required": [],
        },
        handler=skip_reply,
        handler_module_path=__name__,
    )


def clone_toolset_with_tools(existing_toolset: Any, tools: list[FunctionTool]) -> ToolSet:
    """Shallow-clone an existing ToolSet (or create one) and add request-scoped tools."""
    cloned = ToolSet()
    existing_tools = list(getattr(existing_toolset, "tools", []) or [])
    for item in existing_tools:
        cloned.add_tool(item)
    for tool in tools:
        cloned.add_tool(tool)
    return cloned


def clone_toolset_with_tool(existing_toolset: Any, tool: FunctionTool) -> ToolSet:
    """Shallow-clone an existing ToolSet (or create one) and add a single request-scoped tool."""
    return clone_toolset_with_tools(existing_toolset, [tool])
