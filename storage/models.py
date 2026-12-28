"""Data models for SQLite group message caching."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class CachedMessage:
    """Single cached group chat message."""

    group_id: str
    umo: str
    sender_id: str
    sender_name: str
    role: str  # "user" | "self" | "other_bot"
    text: str
    ts: str
    epoch: float
    seq: int = 0
    msg_id: str = ""
    is_at_bot: bool = False
    is_wake: bool = False
    reply_to_msg_id: str = ""
    mentions: list[str] = field(default_factory=list)
    media: list[dict[str, Any]] = field(default_factory=list)

    def role_label(self) -> str:
        if self.role == "self":
            return "我自己"
        if self.role == "other_bot":
            return "其他Bot"
        return "群成员"

    def format_line(self) -> str:
        parts = [f"seq=#{self.seq}"]
        if self.msg_id:
            parts.append(f"msg_id={self.msg_id}")
        # Prefer compact HH:MM:SS display while keeping date prefix if present
        ts_short = self.ts[11:19] if len(self.ts) >= 19 and "T" in self.ts else self.ts
        parts.append(ts_short)
        parts.append(self.role_label())
        parts.append(f"{self.sender_name}({self.sender_id})")
        if self.reply_to_msg_id:
            parts.append(f"回复msg_id={self.reply_to_msg_id}")
        if self.is_at_bot:
            parts.append("@了我")

        body_parts: list[str] = []
        if self.text:
            body_parts.append(self.text)
        for item in self.media:
            mtype = str(item.get("type", "media"))
            caption = str(item.get("caption", "")).strip()
            if mtype.lower() == "image":
                if caption:
                    body_parts.append(f"[图片: {caption}]")
                elif not self.text:
                    body_parts.append("[纯图片(无配文)]")
                else:
                    body_parts.append("[图片]")
            elif caption:
                body_parts.append(f"[{mtype}: {caption}]")
            else:
                body_parts.append(f"[{mtype}]")
        body = " ".join(body_parts).strip() or "[空消息]"
        return f"[{' | '.join(parts)}] {body}"


@dataclass(slots=True)
class GroupState:
    """Per-group cursor and anti-loop/cooldown state."""

    group_id: str
    umo: str
    last_seq: int = 0
    last_read_seq: int = 0
    last_message_epoch: float = 0.0
    last_bot_reply_epoch: float = 0.0
    consecutive_bot_turns: int = 0
    last_human_epoch: float = 0.0
    unread_has_mention: bool = False

    @property
    def unread_count(self) -> int:
        return max(0, self.last_seq - self.last_read_seq)


@dataclass(slots=True)
class ReadMessagesResult:
    """Paginated read result from SQLite cache store."""

    group_id: str
    messages: list[CachedMessage]
    total_matching: int
    applied_limit: int
    has_more: bool
    oldest_seq: int | None
    newest_seq: int | None
    only_unread: bool
    truncated_by_chars: bool = False

    def format_for_llm(self, *, max_chars: int = 12000) -> str:
        """Render messages for LLM consumption, prioritizing newest messages on char cap."""
        if not self.messages:
            scope = "未读" if self.only_unread else "历史"
            return f"群 {self.group_id} 当前没有{scope}消息。"

        lines = [m.format_line() for m in self.messages]
        kept_lines: list[str] = []
        kept_msgs: list[CachedMessage] = []
        total_len = 0
        truncated = False
        # Reserve space for header
        budget = max(200, int(max_chars) - 240)

        for msg, line in zip(reversed(self.messages), reversed(lines)):
            line_cost = len(line) + 1
            if kept_lines and total_len + line_cost > budget:
                truncated = True
                break
            if not kept_lines and line_cost > budget:
                kept_lines.append(line[:budget] + "...(截断)")
                kept_msgs.append(msg)
                truncated = True
                break
            kept_lines.append(line)
            kept_msgs.append(msg)
            total_len += line_cost

        kept_lines.reverse()
        kept_msgs.reverse()

        scope_label = "未读" if self.only_unread else "全部"
        oldest = kept_msgs[0].seq if kept_msgs else None
        newest = kept_msgs[-1].seq if kept_msgs else None
        has_more = self.has_more or truncated
        header_parts = [
            f"群 {self.group_id} 缓存记录（范围={scope_label}）",
            f"返回 {len(kept_msgs)}/{self.total_matching} 条（limit={self.applied_limit}）",
        ]
        if oldest is not None and newest is not None:
            header_parts.append(f"seq=#{oldest}~#{newest}")
        if has_more and oldest is not None:
            header_parts.append(f"has_more=true（查看更早消息可传 before_seq={oldest}, only_unread=false）")
        else:
            header_parts.append("has_more=false")
        if truncated:
            header_parts.append(f"触发字符上限({max_chars})已优先保留最新消息")

        header = " | ".join(header_parts)
        return header + "\n" + "\n".join(kept_lines)
