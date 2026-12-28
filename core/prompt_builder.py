"""System prompt builder supporting reuse_persona, custom, and hybrid modes."""

from __future__ import annotations

from typing import Any

from .config_manager import DEFAULT_PATROL_CUSTOM_PROMPT, EffectiveGroupConfig

_PATROL_TOOL_PROTOCOL = (
    "\n\n[自主群聊巡检工具规范]\n"
    "- 你当前的普通文本回复【不会】发送到 QQ 群。\n"
    "- 请先调用 `read_group_messages` 查看该群最新的未读聊天缓存记录（必要时可传 `only_unread=false` 查看更多上下文）。\n"
    "- 如果判断适合发言，请调用 `send_group_message` 将消息发出（可按需传入 `reply_to_msg_id` 引用回复或 `at_user_id` 提及对方）。\n"
    "- 如果判断无需发言（话题已结束、无关闲聊、仅客套、或群内其他 Bot 正在互相礼貌回复），"
    "请调用 `skip_reply` 结束本轮，不要调用 `send_group_message`。"
)


def _extract_persona_prompt(persona_obj: Any) -> str:
    if persona_obj is None:
        return ""
    if isinstance(persona_obj, dict):
        return str(persona_obj.get("prompt") or persona_obj.get("system_prompt") or "").strip()
    for attr in ("prompt", "system_prompt"):
        val = getattr(persona_obj, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


async def resolve_persona_prompt(
    context: Any,
    umo: str,
    persona_id: str = "",
) -> tuple[str, str]:
    """Fetch persona prompt from AstrBot 4.30.0 persona_manager.

    Returns:
        (resolved_persona_name, system_prompt_text)
    """
    persona_mgr = getattr(context, "persona_manager", None)
    if persona_mgr is None:
        return ("none", "")

    pid = str(persona_id or "").strip()
    if pid:
        # 1) Try sync v3 lookup
        if hasattr(persona_mgr, "get_persona_v3_by_id"):
            p = persona_mgr.get_persona_v3_by_id(pid)
            text = _extract_persona_prompt(p)
            if text:
                return (pid, text)
        # 2) Try async get_persona
        if hasattr(persona_mgr, "get_persona"):
            try:
                p = await persona_mgr.get_persona(pid)
                text = _extract_persona_prompt(p)
                if text:
                    return (pid, text)
            except Exception:
                pass

    # Fallback: group's default/selected persona
    if hasattr(persona_mgr, "get_default_persona_v3"):
        try:
            p = await persona_mgr.get_default_persona_v3(umo=umo)
            text = _extract_persona_prompt(p)
            name = (
                p.get("name")
                if isinstance(p, dict)
                else getattr(p, "name", None) or getattr(p, "persona_id", "default")
            )
            if text:
                return (str(name or "default"), text)
        except Exception:
            pass

    return ("default", "")


async def build_patrol_system_prompt(
    context: Any,
    umo: str,
    cfg: EffectiveGroupConfig,
) -> tuple[str, dict[str, Any]]:
    """Construct the patrol system prompt based on reuse_persona / custom / hybrid mode."""
    mode = cfg.patrol_prompt_mode
    custom_text = (cfg.patrol_custom_prompt or DEFAULT_PATROL_CUSTOM_PROMPT).strip()
    meta: dict[str, Any] = {"mode": mode, "persona_used": None}
    protocol = _PATROL_TOOL_PROTOCOL
    if cfg.patrol_image_mode == "on_demand":
        protocol += (
            "\n- 记录中如含图片占位（`[图片]` / `[纯图片(无配文)]`），仅当群友明确喊你看图或就图片向你提问时"
            "再调用 `view_group_image(seq=...)` 查看；未喊你看的图片切勿主动看图或点评，直接按文字决定或 `skip_reply`。"
        )

    if mode == "custom":
        prompt = custom_text + protocol
        return prompt, meta

    persona_name, persona_prompt = await resolve_persona_prompt(
        context, umo, persona_id=cfg.patrol_persona_id
    )
    meta["persona_used"] = persona_name if persona_prompt else None

    if mode == "hybrid":
        parts = []
        if persona_prompt:
            parts.append(persona_prompt)
        if custom_text:
            parts.append(custom_text)
        parts.append(protocol.strip())
        return "\n\n".join(parts), meta

    # Default: reuse_persona
    if persona_prompt:
        return persona_prompt + protocol, meta
    return custom_text + protocol, meta
