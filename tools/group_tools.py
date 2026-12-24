"""Toolified group cache inspection and selective message sending for AstrBot 4.30.0."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from ..core.config_manager import EffectiveGroupConfig, GroupConfigManager
from ..core.debug_logger import PluginDebugLogger
from ..core.guard import can_send_in_turn
from ..storage.cache_store import SQLiteGroupCacheStore
from ..storage.models import CachedMessage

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
    read_summary_lines: list[str] = field(default_factory=list)
    tool_events: list[dict[str, Any]] = field(default_factory=list)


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

    if extra_tools:
        reserved = {"list_group_caches", "read_group_messages", "send_group_message", "skip_reply"}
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


def clone_toolset_with_tool(existing_toolset: Any, tool: FunctionTool) -> ToolSet:
    """Shallow-clone an existing ToolSet (or create one) and add a request-scoped tool."""
    cloned = ToolSet()
    existing_tools = list(getattr(existing_toolset, "tools", []) or [])
    for item in existing_tools:
        cloned.add_tool(item)
    cloned.add_tool(tool)
    return cloned
