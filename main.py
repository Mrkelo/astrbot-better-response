"""AstrBot Better Response plugin entry point.

Dual-channel architecture for AstrBot 4.30.0:
1. Direct wake (@Bot / wake_prefix): keeps native AstrBot direct reply while injecting and
   intercepting <NOREPLY> at priority=100000 (above meme_manager's 99999).
2. Normal group chat: routes all non-command group messages into a SQLite (WAL) cache store
   and stops forced replies; per-group dynamic scheduler periodically wakes an isolated LLM
   Provider (protecting the main session's KV/Prefix cache) with cache-read & send tools.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .core.agent_runner import AutonomousPatrolRunner
from .core.config_manager import (
    GROUP_OVERRIDE_VALIDATORS,
    GroupConfigManager,
)
from .core.debug_logger import PluginDebugLogger
from .core.guard import can_allow_direct_wake, classify_sender
from .core.noreply import extract_plain_text, should_suppress_reply
from .core.scheduler import PerGroupPatrolScheduler
from .core.time_window import check_patrol_time_window
from .storage.cache_store import SQLiteGroupCacheStore
from .storage.models import CachedMessage
from .tools.group_tools import build_direct_skip_reply_tool, clone_toolset_with_tool

try:
    from astrbot.api import AstrBotConfig, logger
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.provider import LLMResponse, ProviderRequest
    from astrbot.api.star import Context, Star, StarTools
    from astrbot.core.message import components as Comp
    from astrbot.core.platform.message_type import MessageType
except Exception:  # pragma: no cover - local pytest fallback when astrbot is absent
    import logging

    logger = logging.getLogger("astrbot_plugin_better_response")
    AstrBotConfig = dict  # type: ignore[misc, assignment]
    AstrMessageEvent = Any  # type: ignore[misc, assignment]
    LLMResponse = Any  # type: ignore[misc, assignment]
    ProviderRequest = Any  # type: ignore[misc, assignment]
    Context = Any  # type: ignore[misc, assignment]

    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any) -> None:
            self.context = context

    class StarTools:  # type: ignore[no-redef]
        @classmethod
        def get_data_dir(cls, plugin_name: str | None = None) -> Path:
            return Path.cwd() / ".local_plugin_data" / (plugin_name or "astrbot_plugin_better_response")

    class _DummyEventMessageType:
        GROUP_MESSAGE = "GroupMessage"

    class _DummyPermissionType:
        ADMIN = "admin"

    class _DummyGroup:
        def command(self, *_args: Any, **_kwargs: Any):
            return lambda fn: fn

    class _DummyFilter:
        EventMessageType = _DummyEventMessageType
        PermissionType = _DummyPermissionType

        @staticmethod
        def event_message_type(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

        @staticmethod
        def on_llm_request(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

        @staticmethod
        def on_llm_response(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

        @staticmethod
        def on_decorating_result(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

        @staticmethod
        def after_message_sent(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

        @staticmethod
        def command_group(*_args: Any, **_kwargs: Any):
            return lambda fn: _DummyGroup()

        @staticmethod
        def permission_type(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

    filter = _DummyFilter()  # type: ignore[assignment]
    Comp = None  # type: ignore[assignment]

    class MessageType:  # type: ignore[no-redef]
        GROUP_MESSAGE = "GroupMessage"


PLUGIN_NAME = "astrbot_plugin_better_response"


class BetterResponsePlugin(Star):
    """Autonomous group reply, SQLite caching, <NOREPLY> suppression, and per-group patrol."""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
        *,
        data_dir: Path | None = None,
    ) -> None:
        super().__init__(context)
        self.raw_config = dict(config) if config is not None else {}
        self.data_dir = Path(data_dir) if data_dir is not None else self._resolve_data_dir()

        self.config_manager = GroupConfigManager(self.raw_config, self.data_dir)
        gcfg = self.config_manager.global_config

        self.debug_logger = PluginDebugLogger(
            self.config_manager.resolve_debug_log_dir(),
            enabled=gcfg.debug_mode,
            retention_days=gcfg.debug_log_retention_days,
            max_mb=gcfg.debug_log_max_mb,
            log_prompt_payload=gcfg.debug_log_prompt_payload,
        )
        self.cache_store = SQLiteGroupCacheStore(
            self.config_manager.resolve_cache_dir(),
            max_image_cache_mb=gcfg.image_cache_max_mb,
        )
        self.patrol_runner = AutonomousPatrolRunner(
            context=self.context,
            cache_store=self.cache_store,
            config_manager=self.config_manager,
            debug_logger=self.debug_logger,
        )
        self.scheduler = PerGroupPatrolScheduler(
            cache_store=self.cache_store,
            config_manager=self.config_manager,
            patrol_runner=self.patrol_runner,
            debug_logger=self.debug_logger,
        )
        self.config_manager.set_on_group_changed(self.scheduler.reschedule_group)
        self._initialized = False

    @staticmethod
    def _resolve_data_dir() -> Path:
        try:
            return Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception:
            return Path("data") / "plugin_data" / PLUGIN_NAME

    async def initialize(self) -> None:
        """Called by AstrBot 4.30.0 plugin manager after instantiation."""
        if self._initialized:
            return
        await self.cache_store.initialize()
        self.scheduler.start()
        self._initialized = True
        self._check_builtin_active_reply_conflict()
        self.debug_logger.info(
            "lifecycle",
            f"插件初始化完成 cache_db={self.cache_store.db_path} log_dir={self.debug_logger.log_dir}",
            payload={
                "enabled": self.config_manager.global_config.enabled,
                "patrol_enabled": self.config_manager.global_config.patrol_enabled,
                "patrol_provider_id": self.config_manager.global_config.patrol_provider_id,
                "debug_mode": self.debug_logger.enabled,
            },
        )

    async def _ensure_initialized(self) -> None:
        if not self._initialized:
            await self.initialize()

    async def terminate(self) -> None:
        """Gracefully stop background scheduler and close SQLite connection."""
        await self.scheduler.stop()
        await self.cache_store.close()
        self._initialized = False
        self.debug_logger.info("lifecycle", "插件已安全停止并关闭 SQLite 连接")

    def _check_builtin_active_reply_conflict(self) -> None:
        try:
            core_cfg = self.context.get_config() if hasattr(self.context, "get_config") else {}
            active_reply = (core_cfg or {}).get("provider_ltm_settings", {}).get("active_reply", {})
            if active_reply.get("enable"):
                self.debug_logger.warning(
                    "lifecycle",
                    "检测到 AstrBot 内置「主动回复 (provider_ltm_settings.active_reply)」仍处于开启状态！"
                    "内置主动回复优先级为 maxsize-2，会抢先触发随机强制回复；请在 WebUI 中关闭内置主动回复。",
                    payload={"active_reply": active_reply},
                )
        except Exception:
            pass

    @staticmethod
    def _is_group_event(event: AstrMessageEvent) -> bool:
        try:
            msg_type = event.get_message_type()
            return msg_type == MessageType.GROUP_MESSAGE or str(msg_type).endswith("GROUP_MESSAGE")
        except Exception:
            return False

    @classmethod
    def _extract_group_id(cls, event: AstrMessageEvent) -> str:
        """Extract group_id from normal events AND AgentWakeupEvent (where message_obj.group_id is empty)."""
        gid = ""
        if hasattr(event, "get_group_id"):
            try:
                gid = str(event.get_group_id() or "").strip()
            except Exception:
                gid = ""
        if gid:
            return gid
        if hasattr(event, "get_extra"):
            direct_gid = event.get_extra("_br_direct_group_id")
            if direct_gid:
                return str(direct_gid).strip()
            meta = event.get_extra("agent_metadata", {})
            if isinstance(meta, dict) and meta.get("br_group_id"):
                return str(meta["br_group_id"]).strip()
        if cls._is_group_event(event):
            session = getattr(event, "session", None)
            if session is not None and getattr(session, "session_id", None):
                return str(session.session_id).split("_")[-1].strip()
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if ":GroupMessage:" in umo:
                return umo.split(":GroupMessage:", 1)[1].split("_")[-1].strip()
        return ""

    @staticmethod
    def _extract_trace_id(event: AstrMessageEvent) -> str | None:
        if not hasattr(event, "get_extra"):
            return None
        tid = event.get_extra("_br_trace_id")
        if tid:
            return str(tid)
        meta = event.get_extra("agent_metadata", {})
        if isinstance(meta, dict) and meta.get("br_trace_id"):
            return str(meta["br_trace_id"])
        return None

    async def _caption_image_best_effort(self, umo: str, image_comp: Any) -> str:
        try:
            core_cfg = self.context.get_config(umo=umo) if hasattr(self.context, "get_config") else {}
            ltm = (core_cfg or {}).get("provider_ltm_settings", {})
            ps = (core_cfg or {}).get("provider_settings", {})
            provider_id = ltm.get("image_caption_provider_id") or ps.get(
                "default_image_caption_provider_id"
            )
            prompt = ps.get("image_caption_prompt") or "请用简短中文描述这张图片的核心内容。"
            provider = (
                self.context.get_provider_by_id(provider_id)
                if provider_id and hasattr(self.context, "get_provider_by_id")
                else None
            )
            if provider is None:
                return ""
            image_ref = ""
            if hasattr(image_comp, "convert_to_file_path"):
                image_ref = await asyncio.wait_for(image_comp.convert_to_file_path(), timeout=15)
            else:
                image_ref = str(getattr(image_comp, "url", "") or getattr(image_comp, "file", ""))
            if not image_ref:
                return ""
            resp = await asyncio.wait_for(
                provider.text_chat(
                    prompt=prompt,
                    session_id=uuid.uuid4().hex,
                    image_urls=[image_ref],
                    persist=False,
                    request_max_retries=1,
                ),
                timeout=25,
            )
            return str(getattr(resp, "completion_text", "") or "").strip()[:300]
        except Exception as exc:
            self.debug_logger.debug("route", f"图片描述生成失败（已降级占位）: {exc}")
            return ""

    async def _extract_cached_message(
        self,
        event: AstrMessageEvent,
        *,
        group_id: str,
        sender_role: str,
        enable_image_caption: bool,
    ) -> CachedMessage:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        sender_id = str(event.get_sender_id() or "")
        sender_name = str(event.get_sender_name() or sender_id or "unknown")
        self_id = str(event.get_self_id() or "")
        msg_obj = getattr(event, "message_obj", None)
        msg_id = str(getattr(msg_obj, "message_id", "") or "")

        mentions: list[str] = []
        reply_to_msg_id = ""
        media: list[dict[str, Any]] = []
        text_parts: list[str] = []

        raw_components = []
        if hasattr(event, "get_messages"):
            try:
                raw_components = list(event.get_messages() or [])
            except Exception:
                raw_components = []

        is_at_bot = False
        for comp in raw_components:
            cname = type(comp).__name__
            if cname == "Plain":
                txt = str(getattr(comp, "text", "") or "")
                if txt:
                    text_parts.append(txt)
            elif cname == "At":
                qq = str(getattr(comp, "qq", "") or "")
                if qq:
                    mentions.append(qq)
                    if self_id and qq == self_id:
                        is_at_bot = True
            elif cname == "Reply":
                rid = str(getattr(comp, "id", "") or "")
                if rid and not reply_to_msg_id:
                    reply_to_msg_id = rid
            elif cname == "Image":
                caption = ""
                if enable_image_caption:
                    caption = await self._caption_image_best_effort(umo, comp)
                raw_path = str(getattr(comp, "path", "") or getattr(comp, "file", "") or "").strip()
                raw_url = str(getattr(comp, "url", "") or "").strip()
                saved_path = ""
                remote_url = ""
                # Prefer persisting already-localized image file into <cache_dir>/images/
                for cand in (raw_path, raw_url):
                    if cand and not cand.startswith(("http://", "https://", "base64://")):
                        clean_cand = cand.removeprefix("file:///") if cand.startswith("file:///") else cand
                        if Path(clean_cand).is_file():
                            try:
                                saved_path = await self.cache_store.cache_local_image(clean_cand)
                            except Exception as exc:
                                self.debug_logger.debug("route", f"复制本地图片到缓存失败: {exc}")
                            break
                if raw_url.startswith(("http://", "https://")):
                    remote_url = raw_url
                media_item: dict[str, Any] = {"type": "image", "caption": caption}
                if saved_path:
                    media_item["path"] = saved_path
                if remote_url:
                    media_item["url"] = remote_url
                media.append(media_item)
            elif cname in ("Record", "Video", "File", "Forward", "Json", "Face"):
                media.append({"type": cname.lower(), "caption": ""})

        plain_text = "".join(text_parts).strip()
        if not plain_text:
            plain_text = str(getattr(event, "message_str", "") or "").strip()

        now_dt = datetime.now().astimezone()
        is_wake = bool(getattr(event, "is_at_or_wake_command", False))
        return CachedMessage(
            group_id=group_id,
            umo=umo,
            sender_id=sender_id,
            sender_name=sender_name,
            role=sender_role,
            text=plain_text,
            ts=now_dt.isoformat(timespec="seconds"),
            epoch=now_dt.timestamp(),
            msg_id=msg_id,
            is_at_bot=is_at_bot,
            is_wake=is_wake,
            reply_to_msg_id=reply_to_msg_id,
            mentions=mentions,
            media=media,
        )

    # ------------------------------------------------------------------
    # 1. Group Message Routing & SQLite Caching (priority = -100)
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=-100)
    async def on_group_message(self, event: AstrMessageEvent) -> None:
        """Route all non-command group messages into SQLite cache and split direct vs patrol."""
        await self._ensure_initialized()
        if not self._is_group_event(event):
            return

        group_id = str(event.get_group_id() or "").strip()
        if not group_id or not self.config_manager.is_group_allowed(group_id):
            return

        trace_id = self.debug_logger.new_trace_id()
        g_global = self.config_manager.global_config

        # Pass through matched slash/registered commands without interfering
        if g_global.pass_through_commands:
            parsed_params = event.get_extra("handlers_parsed_params", {}) if hasattr(event, "get_extra") else {}
            if parsed_params:
                self.debug_logger.debug(
                    "route",
                    "命中已注册指令，原样放行",
                    group_id=group_id,
                    trace_id=trace_id,
                    payload={"handlers": list(parsed_params.keys())},
                )
                return

        # Skip if already stopped or answered by a higher-priority plugin (e.g. multi_parser)
        if (hasattr(event, "is_stopped") and event.is_stopped()) or getattr(
            event, "_has_send_oper", False
        ):
            self.debug_logger.debug(
                "route",
                "消息已被其他更高优先级插件处理，跳过路由",
                group_id=group_id,
                trace_id=trace_id,
            )
            return

        gcfg = self.config_manager.get_group_config(group_id)
        self_id = str(event.get_self_id() or "")
        self.scheduler.remember_bot_identity(group_id, self_id, "bot")

        sender_id = str(event.get_sender_id() or "")
        sender_role = classify_sender(sender_id, self_id, gcfg)

        cached = await self._extract_cached_message(
            event,
            group_id=group_id,
            sender_role=sender_role,
            enable_image_caption=gcfg.enable_image_caption,
        )
        saved_msg, state = await self.cache_store.append_message(
            cached,
            mark_self_as_read=(sender_role == "self"),
        )

        is_direct_wake = bool(getattr(event, "is_at_or_wake_command", False))
        if not is_direct_wake:
            # Normal group chat: cached for periodic autonomous patrol, block forced LLM reply.
            event.stop_event()
            self.debug_logger.debug(
                "route",
                f"普通群消息已入缓存 seq=#{saved_msg.seq}，已阻断强制回复等待巡检",
                group_id=group_id,
                trace_id=trace_id,
                payload={
                    "sender_id": sender_id,
                    "role": sender_role,
                    "unread": state.unread_count,
                    "text": saved_msg.text[:200],
                },
            )
            if (
                gcfg.patrol_enabled
                and gcfg.patrol_unread_threshold > 0
                and state.unread_count >= gcfg.patrol_unread_threshold
            ):
                self.scheduler.trigger_threshold_patrol(
                    group_id,
                    unread_count=state.unread_count,
                    threshold=gcfg.patrol_unread_threshold,
                )
            return

        # Direct @Bot or wake_prefix: check optional hard guard (disabled by default)
        guard_res = can_allow_direct_wake(state, sender_role, gcfg)
        if not guard_res.allowed:
            event.stop_event()
            self.debug_logger.debug(
                "route",
                f"直接唤醒被护栏拦截 ({guard_res.reason})，已静默",
                group_id=group_id,
                trace_id=trace_id,
                payload={"sender_id": sender_id, "role": sender_role},
            )
            return

        if hasattr(event, "set_extra"):
            event.set_extra("_br_direct_group_id", group_id)
            event.set_extra("_br_trace_id", trace_id)
            event.set_extra("_br_cached_seq", saved_msg.seq)
        self.debug_logger.debug(
            "route",
            f"直接唤醒(@Bot/唤醒词)已入缓存 seq=#{saved_msg.seq}，放行至原生默认回复通道 ({guard_res.reason})",
            group_id=group_id,
            trace_id=trace_id,
            payload={"sender_id": sender_id, "role": sender_role, "text": saved_msg.text[:200]},
        )

    # ------------------------------------------------------------------
    # 2. Direct Wake <NOREPLY> Hooks (priority = 100000 > meme_manager 99999)
    # ------------------------------------------------------------------
    @filter.on_llm_request(priority=100000)
    async def on_llm_request_inject_noreply(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> None:
        """Inject <NOREPLY> prompt and optional skip_reply tool into direct & shared-patrol requests."""
        if not self._is_group_event(event):
            return
        group_id = self._extract_group_id(event)
        if not group_id or not self.config_manager.is_group_allowed(group_id):
            return

        g = self.config_manager.global_config
        gcfg = self.config_manager.get_group_config(group_id)
        trace_id = self._extract_trace_id(event)
        current_sys = str(getattr(req, "system_prompt", "") or "")
        injected_parts: list[str] = []

        if g.inject_noreply_prompt and g.direct_noreply_prompt.strip():
            addon = g.direct_noreply_prompt.strip()
            if g.noreply_token != "<NOREPLY>":
                addon = addon.replace("<NOREPLY>", g.noreply_token)
            if addon not in current_sys:
                injected_parts.append(addon)

        tool_injected = False
        if gcfg.enable_skip_reply_tool:
            skip_tool = build_direct_skip_reply_tool(
                cache_store=self.cache_store,
                debug_logger=self.debug_logger,
                noreply_token=g.noreply_token,
            )
            req.func_tool = clone_toolset_with_tool(getattr(req, "func_tool", None), skip_tool)
            tool_injected = True
            tool_prompt = (g.skip_reply_tool_prompt or "").strip()
            if tool_prompt and tool_prompt not in current_sys:
                injected_parts.append(tool_prompt)

        if injected_parts:
            merged_addon = "\n\n".join(injected_parts)
            req.system_prompt = f"{current_sys}\n\n{merged_addon}".strip() if current_sys else merged_addon

        if injected_parts or tool_injected:
            self.debug_logger.debug(
                "noreply",
                f"已向群聊主会话 LLM 请求注入静默能力 (token={g.noreply_token}, skip_reply_tool={tool_injected})",
                group_id=group_id,
                trace_id=trace_id,
                payload={
                    "tool_injected": tool_injected,
                    "addon_preview": "\n\n".join(injected_parts)[:400],
                },
                is_prompt_payload=True,
            )

    @filter.on_llm_response(priority=100000)
    async def on_llm_response_check_noreply(
        self,
        event: AstrMessageEvent,
        resp: LLMResponse,
    ) -> None:
        """Intercept <NOREPLY> or skip_reply tool flag before downstream plugins & history commit."""
        if resp is None or not self._is_group_event(event):
            return
        group_id = self._extract_group_id(event)
        if not group_id or not self.config_manager.is_group_allowed(group_id):
            return

        g = self.config_manager.global_config
        raw_text = str(getattr(resp, "completion_text", "") or "")
        trace_id = self._extract_trace_id(event)
        flagged_by_tool = (
            bool(event.get_extra("_br_noreply", False)) if hasattr(event, "get_extra") else False
        )
        matched_by_token = should_suppress_reply(
            raw_text, token=g.noreply_token, mode=g.noreply_match_mode
        )

        if flagged_by_tool or matched_by_token:
            if hasattr(event, "set_extra"):
                event.set_extra("_br_noreply", True)
            resp.completion_text = ""
            # Stop event right here so session._finish_turn skips save_agent_history()
            # (zero silent-turn history pollution while keeping KV prefix hot!)
            if hasattr(event, "stop_event"):
                event.stop_event()
            cached_seq = event.get_extra("_br_cached_seq") if hasattr(event, "get_extra") else None
            if cached_seq is None and hasattr(event, "get_extra"):
                meta = event.get_extra("agent_metadata", {})
                if isinstance(meta, dict):
                    cached_seq = meta.get("br_snapshot_seq")
            if cached_seq is not None:
                try:
                    await self.cache_store.mark_read(group_id, up_to_seq=int(cached_seq))
                except Exception:
                    pass
            reason_tag = "skip_reply工具" if flagged_by_tool else g.noreply_token
            self.debug_logger.debug(
                "noreply",
                f"on_llm_response 命中静默 ({reason_tag})，已清空文本并阻断落库与发送",
                group_id=group_id,
                trace_id=trace_id,
                payload={
                    "flagged_by_tool": flagged_by_tool,
                    "matched_by_token": matched_by_token,
                    "skip_reason": event.get_extra("_br_skip_reason", "") if hasattr(event, "get_extra") else "",
                    "raw_text": raw_text[:400],
                },
                is_prompt_payload=True,
            )
        else:
            self.debug_logger.debug(
                "noreply",
                "on_llm_response 正常放行回发",
                group_id=group_id,
                trace_id=trace_id,
                payload={"reply_preview": raw_text[:200]},
                is_prompt_payload=True,
            )

    @filter.on_decorating_result(priority=100000)
    async def on_decorating_result_suppress(self, event: AstrMessageEvent) -> None:
        """Final barrier before meme_manager(99999) and RespondStage."""
        if not self._is_group_event(event):
            return
        group_id = self._extract_group_id(event)
        if not group_id or not self.config_manager.is_group_allowed(group_id):
            return

        g = self.config_manager.global_config
        result = event.get_result() if hasattr(event, "get_result") else None
        chain = getattr(result, "chain", None) if result is not None else None
        chain_text = extract_plain_text(chain)
        flagged = bool(event.get_extra("_br_noreply", False)) if hasattr(event, "get_extra") else False
        matched_in_chain = should_suppress_reply(
            chain_text, token=g.noreply_token, mode=g.noreply_match_mode
        )

        if flagged or matched_in_chain:
            if isinstance(chain, list):
                chain.clear()
            if hasattr(event, "clear_result"):
                event.clear_result()
            event.stop_event()
            trace_id = self._extract_trace_id(event)
            self.debug_logger.debug(
                "noreply",
                "on_decorating_result 已清空结果链并 stop_event()，零内容发往 QQ",
                group_id=group_id,
                trace_id=trace_id,
                payload={"flagged": flagged, "matched_in_chain": matched_in_chain},
            )

    @filter.after_message_sent()
    async def after_direct_message_sent(self, event: AstrMessageEvent) -> None:
        """Record bot's direct/shared-patrol reply into SQLite cache (role='self') and advance cursor."""
        if not self._is_group_event(event):
            return
        if hasattr(event, "get_extra") and event.get_extra("_br_noreply", False):
            return
        group_id = self._extract_group_id(event)
        if not group_id or not self.config_manager.is_group_allowed(group_id):
            return
        # Avoid double recording command replies (e.g. /br status)
        if hasattr(event, "get_extra") and event.get_extra("handlers_parsed_params", {}):
            return

        result = event.get_result() if hasattr(event, "get_result") else None
        chain = getattr(result, "chain", None) if result is not None else None
        sent_text = extract_plain_text(chain).strip()
        if not sent_text:
            return

        now_dt = datetime.now().astimezone()
        self_msg = CachedMessage(
            group_id=group_id,
            umo=str(getattr(event, "unified_msg_origin", "") or ""),
            sender_id=str(event.get_self_id() or "bot"),
            sender_name="bot",
            role="self",
            text=sent_text,
            ts=now_dt.isoformat(timespec="seconds"),
            epoch=now_dt.timestamp(),
        )
        try:
            saved, _ = await self.cache_store.append_message(self_msg, mark_self_as_read=True)
            trace_id = self._extract_trace_id(event)
            self.debug_logger.debug(
                "noreply",
                f"主会话回复已回写 SQLite 缓存 seq=#{saved.seq}",
                group_id=group_id,
                trace_id=trace_id,
                payload={"text": sent_text[:200]},
                is_prompt_payload=True,
            )
        except Exception as exc:
            self.debug_logger.error("noreply", f"回写直接回复失败: {exc}", group_id=group_id, exc=exc)

    # ------------------------------------------------------------------
    # 3. Admin Command Group: /br
    # ------------------------------------------------------------------
    @filter.command_group("br")
    def br_group(self):
        """Better Response 自主群聊管理指令"""

    @br_group.command("status")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_status(self, event: AstrMessageEvent):
        await self._ensure_initialized()
        states = await self.cache_store.list_groups()
        g = self.config_manager.global_config
        img_cnt, img_bytes = await self.cache_store.get_image_cache_stats()
        img_mb = round(img_bytes / (1024 * 1024), 2)
        img_cap_str = f"{g.image_cache_max_mb}MB" if g.image_cache_max_mb > 0 else "不限"
        lines = [
            "=== Better Response 状态 ===",
            f"总开关: {'开' if g.enabled else '关'} | 巡检调度: {'暂停' if self.scheduler.paused else ('运行中' if self.scheduler.running else '未启动')}",
            f"全局巡检模式: {g.patrol_session_mode} | 独立模型: {g.patrol_provider_id or '(回退主模型)'} | 提示词模式: {g.patrol_prompt_mode}",
            f"SQLite 缓存: {self.cache_store.db_path}",
            f"图片缓存: {img_mb}MB / {img_cap_str} ({img_cnt} 张)",
            f"Debug 模式: {'开' if self.debug_logger.enabled else '关'} | 日志目录: {self.debug_logger.log_dir}",
            f"多Bot轮数硬上限: {'开 (' + str(g.max_consecutive_bot_turns) + ')' if g.enable_bot_loop_limit else '关 (LLM自主决定)'}",
            f"已缓存群数: {len(states)}",
        ]
        for st in states[:15]:
            gcfg = self.config_manager.get_group_config(st.group_id)
            rem = self.scheduler.get_next_patrol_remaining(st.group_id)
            rem_str = f"{rem}s" if rem is not None else "待排期"
            mode_label = "共享主会话" if gcfg.patrol_session_mode == "shared_main_session" else f"独立:{gcfg.patrol_provider_id or '主模型'}"
            tw_ok, tw_reason = check_patrol_time_window(
                quiet_hours_enabled=gcfg.quiet_hours_enabled,
                quiet_hours=gcfg.quiet_hours,
                patrol_active_hours=gcfg.patrol_active_hours,
                timezone_name=gcfg.quiet_hours_timezone,
            )
            tw_tag = "时段:正常" if tw_ok else f"时段:静默({tw_reason})"
            th_tag = f"阈值:{gcfg.patrol_unread_threshold}条" if gcfg.patrol_unread_threshold > 0 else "阈值:关"
            timer_tag = f"定时:{gcfg.patrol_interval_seconds}s/下次:{rem_str}" if gcfg.patrol_interval_seconds > 0 else "定时:关"
            lines.append(
                f"- 群 {st.group_id}: 未读={st.unread_count}, 连续Bot轮={st.consecutive_bot_turns}, "
                f"巡检={'开' if gcfg.patrol_enabled else '关'}({timer_tag}, {th_tag}), "
                f"会话={mode_label}, {tw_tag}, 读限={gcfg.default_read_limit}/{gcfg.max_read_limit}"
            )
        yield event.plain_result("\n".join(lines))

    @br_group.command("patrol")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_patrol(self, event: AstrMessageEvent, group_id: str = ""):
        await self._ensure_initialized()
        gid = str(group_id or event.get_group_id() or "").strip()
        if not gid:
            yield event.plain_result("请指定群号，或在群聊中直接执行 /br patrol。")
            return
        outcome = await self.scheduler.run_group_now(gid, force=True)
        yield event.plain_result(
            f"群 {gid} 手动巡检完成: executed={outcome.executed}, reason={outcome.reason}, "
            f"provider={outcome.provider_id or '-'}, sent={outcome.sent_count}, "
            f"skipped={outcome.skipped}({outcome.skip_reason or '-'}), {outcome.elapsed_ms}ms [trace={outcome.trace_id}]"
        )

    @br_group.command("read")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_read(self, event: AstrMessageEvent, group_id: str = "", limit: int = 0):
        await self._ensure_initialized()
        gid = str(group_id or event.get_group_id() or "").strip()
        if not gid:
            yield event.plain_result("请指定群号，或在群聊中执行 /br read。")
            return
        gcfg = self.config_manager.get_group_config(gid)
        req_limit = gcfg.default_read_limit if limit <= 0 else limit
        res = await self.cache_store.read_messages(
            gid,
            only_unread=False,
            limit=req_limit,
            max_limit=gcfg.max_read_limit,
        )
        yield event.plain_result(res.format_for_llm(max_chars=min(gcfg.max_read_chars, 3500)))

    @br_group.command("reset")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_reset(self, event: AstrMessageEvent, group_id: str = ""):
        await self._ensure_initialized()
        gid = str(group_id or event.get_group_id() or "").strip()
        if not gid:
            yield event.plain_result("请指定群号，或在群聊中执行 /br reset。")
            return
        state = await self.cache_store.reset_group_state(gid)
        if state is None:
            yield event.plain_result(f"群 {gid} 尚无缓存状态。")
            return
        yield event.plain_result(
            f"已重置群 {gid} 游标至 seq=#{state.last_read_seq}，连续 Bot 轮数与冷却已清零。"
        )

    @br_group.command("toggle")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_toggle(self, event: AstrMessageEvent):
        await self._ensure_initialized()
        self.scheduler.set_paused(not self.scheduler.paused)
        status = "已暂停" if self.scheduler.paused else "已恢复运行"
        self.debug_logger.info("config", f"管理员切换巡检调度状态: {status}")
        yield event.plain_result(f"定时自主巡检{status}。")

    @br_group.command("debug")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_debug(self, event: AstrMessageEvent, action: str = "status", lines: int = 20):
        await self._ensure_initialized()
        act = str(action or "status").strip().lower()
        if act in ("on", "true", "1", "开"):
            self.debug_logger.set_enabled(True)
            self.debug_logger.info("config", "管理员开启 Debug 模式")
            yield event.plain_result(
                f"Debug 模式已开启。日志文件：{self.debug_logger.current_log_file()}"
            )
            return
        if act in ("off", "false", "0", "关"):
            self.debug_logger.info("config", "管理员关闭 Debug 模式")
            self.debug_logger.set_enabled(False)
            yield event.plain_result("Debug 模式已关闭（ERROR/WARNING 仍持续落盘）。")
            return
        if act == "tail":
            entries = self.debug_logger.tail(lines=lines)
            if not entries:
                yield event.plain_result(f"暂无日志记录（目录：{self.debug_logger.log_dir}）。")
                return
            text = "\n".join(entries)
            if len(text) > 3500:
                text = "...(仅展示末尾)\n" + text[-3500:]
            yield event.plain_result(text)
            return
        yield event.plain_result(
            f"Debug 状态: {'开' if self.debug_logger.enabled else '关'}\n"
            f"当前日志文件: {self.debug_logger.current_log_file()}\n"
            "用法: /br debug on | off | status | tail [行数]"
        )

    @br_group.command("group")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_group(self, event: AstrMessageEvent):
        """Manage per-group dynamic overrides: list | show | set | prompt | reset."""
        await self._ensure_initialized()
        raw_str = str(getattr(event, "message_str", "") or "").strip()
        # Extract tokens after "group"
        tokens = raw_str.split()
        after_group: list[str] = []
        for idx, tok in enumerate(tokens):
            if tok == "group":
                after_group = tokens[idx + 1 :]
                break
        if not after_group:
            after_group = ["list"]

        sub = after_group[0].lower()
        rest = after_group[1:]

        if sub == "list":
            overrides = self.config_manager.list_overridden_groups()
            if not overrides:
                yield event.plain_result(
                    "当前没有任何分群独立覆写（全部群使用全局默认配置）。\n"
                    "可用: /br group set <群号> <配置项> <值>\n"
                    f"支持配置项: {', '.join(sorted(GROUP_OVERRIDE_VALIDATORS.keys()))}"
                )
                return
            lines = ["已配置分群覆写的群列表："]
            for gid, kv in overrides.items():
                lines.append(f"- 群 {gid}: {json.dumps(kv, ensure_ascii=False)}")
            yield event.plain_result("\n".join(lines))
            return

        if sub == "show":
            gid = rest[0] if rest else str(event.get_group_id() or "").strip()
            if not gid:
                yield event.plain_result("用法: /br group show <群号>")
                return
            gcfg = self.config_manager.get_group_config(gid)
            lines = [f"=== 群 {gid} 当前生效配置 ==="]
            for key in sorted(GROUP_OVERRIDE_VALIDATORS.keys()):
                val = getattr(gcfg, key)
                src = gcfg.override_sources.get(key, "global")
                val_str = str(val)
                if key == "patrol_custom_prompt" and len(val_str) > 80:
                    val_str = val_str[:80] + "..."
                lines.append(f"- {key} = {val_str}  [{src}]")
            yield event.plain_result("\n".join(lines))
            return

        if sub == "set":
            if len(rest) < 3:
                yield event.plain_result(
                    "用法: /br group set <群号> <配置项> <值>\n"
                    "示例: /br group set 123456789 patrol_interval_seconds 45\n"
                    "示例: /br group set 123456789 patrol_provider_id openai/gpt-4o-mini\n"
                    f"支持配置项: {', '.join(sorted(GROUP_OVERRIDE_VALIDATORS.keys()))}"
                )
                return
            gid, key = rest[0], rest[1]
            # Preserve spaces in value if any
            raw_val = " ".join(rest[2:])
            try:
                updated = self.config_manager.set_group_override(gid, key, raw_val)
            except ValueError as exc:
                yield event.plain_result(f"设置失败：{exc}")
                return
            self.debug_logger.info(
                "config",
                f"分群动态配置已更新: group={gid} {key}={getattr(updated, key)!r}",
                group_id=gid,
            )
            yield event.plain_result(
                f"已动态更新群 {gid}: {key} = {getattr(updated, key)!r}（已持久化并立即生效）"
            )
            return

        if sub == "prompt":
            if len(rest) < 2:
                yield event.plain_result("用法: /br group prompt <群号> <独立巡检提示词内容>")
                return
            gid = rest[0]
            prompt_text = " ".join(rest[1:])
            self.config_manager.set_group_override(gid, "patrol_custom_prompt", prompt_text)
            self.debug_logger.info(
                "config",
                f"已更新群 {gid} 独立巡检提示词 (len={len(prompt_text)})",
                group_id=gid,
            )
            yield event.plain_result(
                f"已更新群 {gid} 的 patrol_custom_prompt（共 {len(prompt_text)} 字）。"
                "若需纯独立提示词生效，请确认 patrol_prompt_mode 为 custom 或 hybrid。"
            )
            return

        if sub == "reset":
            gid = rest[0] if rest else str(event.get_group_id() or "").strip()
            key = rest[1] if len(rest) >= 2 else None
            if not gid:
                yield event.plain_result("用法: /br group reset <群号> [配置项]")
                return
            try:
                self.config_manager.reset_group_override(gid, key)
            except ValueError as exc:
                yield event.plain_result(f"重置失败：{exc}")
                return
            target_desc = f"配置项 {key}" if key else "全部动态覆写"
            self.debug_logger.info("config", f"已重置群 {gid} {target_desc}", group_id=gid)
            yield event.plain_result(f"已重置群 {gid} 的{target_desc}（已立即生效）。")
            return

        yield event.plain_result(
            "未知子命令。用法:\n"
            "/br group list\n"
            "/br group show [群号]\n"
            "/br group set <群号> <配置项> <值>\n"
            "/br group prompt <群号> <提示词>\n"
            "/br group reset <群号> [配置项]"
        )
