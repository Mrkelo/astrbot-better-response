"""Autonomous single-group patrol runner powered by AstrBot 4.30.0 tool_loop_agent."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..storage.cache_store import SQLiteGroupCacheStore
from ..storage.models import CachedMessage, GroupState
from ..tools.group_tools import PatrolTurnTracker, build_patrol_toolset
from .config_manager import DEFAULT_SHARED_PATROL_PROMPT, EffectiveGroupConfig, GroupConfigManager
from .debug_logger import PluginDebugLogger
from .guard import can_trigger_patrol
from .prompt_builder import build_patrol_system_prompt

try:
    from astrbot.core.agent.input import ImageInput, PlainInput
    from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
    from astrbot.core.platform.message_session import MessageSession
except Exception:  # pragma: no cover - local unit test fallback
    @dataclass(frozen=True)
    class PlainInput:  # type: ignore[no-redef]
        text: str

    @dataclass(frozen=True)
    class ImageInput:  # type: ignore[no-redef]
        path: str | None = None
        url: str | None = None
        text: str | None = None

    AgentWakeupEvent = None  # type: ignore[assignment]
    MessageSession = None  # type: ignore[assignment]


@dataclass(slots=True)
class PatrolRunOutcome:
    group_id: str
    trace_id: str
    executed: bool
    reason: str
    provider_id: str = ""
    sent_count: int = 0
    skipped: bool = False
    skip_reason: str = ""
    elapsed_ms: float = 0.0


class AutonomousPatrolRunner:
    """Executes one isolated autonomous patrol turn for a single group."""

    def __init__(
        self,
        *,
        context: Any,
        cache_store: SQLiteGroupCacheStore,
        config_manager: GroupConfigManager,
        debug_logger: PluginDebugLogger,
    ) -> None:
        self.context = context
        self.cache_store = cache_store
        self.config_manager = config_manager
        self.debug_logger = debug_logger

    async def _resolve_provider_id(self, umo: str, cfg: EffectiveGroupConfig) -> str:
        """Prefer per-group / global independent patrol_provider_id to protect main KV cache."""
        if cfg.patrol_provider_id:
            return cfg.patrol_provider_id
        # Fallback to group's current main provider if user left patrol_provider_id empty
        if hasattr(self.context, "get_using_provider_async"):
            prov = await self.context.get_using_provider_async(umo=umo)
        elif hasattr(self.context, "get_using_provider"):
            prov = self.context.get_using_provider(umo=umo)
        else:
            prov = None
        if prov is None:
            return ""
        if hasattr(prov, "meta"):
            try:
                return str(prov.meta().id)
            except Exception:
                pass
        return str(getattr(prov, "id", "") or "")

    def _build_wakeup_event(self, umo: str, prompt: str) -> Any:
        if AgentWakeupEvent is None or MessageSession is None:
            # Lightweight fallback object for unit tests without AstrBot runtime
            return type(
                "_MockWakeupEvent",
                (),
                {
                    "unified_msg_origin": umo,
                    "message_str": prompt,
                    "get_result": lambda self: None,
                },
            )()
        session = MessageSession.from_str(umo)
        platform = self.context.get_platform_inst(session.platform_id)
        if platform is None:
            raise RuntimeError(f"Platform adapter {session.platform_id!r} not found for umo={umo}")
        return AgentWakeupEvent(
            context=self.context,
            session=session,
            platform_meta=platform.meta(),
            prompt=prompt,
            source="plugin",
            source_id="astrbot_plugin_better_response",
        )

    async def _load_optional_conversation_contexts(
        self, umo: str, cfg: EffectiveGroupConfig
    ) -> list[dict[str, Any]]:
        if not cfg.patrol_include_conversation_context:
            return []
        conv_mgr = getattr(self.context, "conversations", None) or getattr(
            self.context, "conversation_manager", None
        )
        if conv_mgr is None:
            return []
        try:
            cid = await conv_mgr.get_curr_conversation_id(umo)
            if not cid:
                return []
            conv = await conv_mgr.get_conversation(umo, cid)
            if conv is None:
                return []
            raw_history = getattr(conv, "history", None)
            if isinstance(raw_history, str):
                messages = json.loads(raw_history)
            elif isinstance(raw_history, list):
                messages = raw_history
            else:
                return []
            max_msgs = max(2, cfg.patrol_conversation_turns * 2)
            cleaned: list[dict[str, Any]] = []
            for item in messages[-max_msgs:]:
                if isinstance(item, dict) and item.get("role") in ("user", "assistant"):
                    cleaned.append({"role": item["role"], "content": str(item.get("content", ""))})
            return cleaned
        except Exception as exc:
            self.debug_logger.error(
                "patrol",
                f"加载主会话历史失败，已降级为空上下文: {exc}",
                group_id=cfg.group_id,
                exc=exc,
            )
            return []

    async def _sync_reply_to_conversation(
        self,
        umo: str,
        cfg: EffectiveGroupConfig,
        tracker: PatrolTurnTracker,
    ) -> None:
        if not cfg.sync_patrol_to_conversation or not tracker.sent_messages:
            return
        conv_mgr = getattr(self.context, "conversations", None) or getattr(
            self.context, "conversation_manager", None
        )
        if conv_mgr is None or not hasattr(conv_mgr, "add_message_pair"):
            return
        try:
            cid = await conv_mgr.get_curr_conversation_id(umo)
            if not cid and hasattr(conv_mgr, "new_conversation"):
                cid = await conv_mgr.new_conversation(umo)
            if not cid:
                return
            context_excerpt = "\n".join(tracker.read_summary_lines[-8:]) or f"群 {cfg.group_id} 近期消息"
            user_msg = {
                "role": "user",
                "content": f"[群聊巡检摘要]\n{context_excerpt}",
            }
            assistant_msg = {
                "role": "assistant",
                "content": "\n".join(tracker.sent_messages),
            }
            await conv_mgr.add_message_pair(cid, user_msg, assistant_msg)
            self.debug_logger.debug(
                "patrol",
                f"已将本轮 {len(tracker.sent_messages)} 条主动发言同步到原生会话 cid={cid}",
                group_id=cfg.group_id,
                trace_id=tracker.trace_id,
            )
        except Exception as exc:
            self.debug_logger.error(
                "patrol",
                f"同步巡检发言到原生会话失败: {exc}",
                group_id=cfg.group_id,
                trace_id=tracker.trace_id,
                exc=exc,
            )

    def _collect_extra_tools(self, cfg: EffectiveGroupConfig) -> list[Any]:
        if not cfg.reuse_active_llm_tools:
            return []
        try:
            mgr = self.context.get_llm_tool_manager()
            return list(getattr(mgr, "func_list", []) or [])
        except Exception:
            return []

    @staticmethod
    def _collect_unread_images(
        messages: list[CachedMessage],
        *,
        enabled: bool,
        max_images: int,
    ) -> list[tuple[str, str, int]]:
        """Extract up to `max_images` newest image refs from messages.

        Returns:
            List of `(kind, ref, msg_seq)` where `kind` is `"path"` or `"url"`,
            ordered chronologically (oldest -> newest among the kept subset).
        """
        if not enabled or max_images <= 0:
            return []
        collected: list[tuple[str, str, int]] = []
        for msg in messages:
            for item in msg.media:
                if str(item.get("type", "")).lower() != "image":
                    continue
                local_path = str(item.get("path", "") or "").strip()
                if local_path and Path(local_path).is_file():
                    collected.append(("path", local_path, msg.seq))
                    continue
                remote_url = str(item.get("url", "") or "").strip()
                if remote_url.startswith(("http://", "https://")):
                    collected.append(("url", remote_url, msg.seq))
        if len(collected) > max_images:
            collected = collected[-max_images:]
        return collected

    async def _run_shared_main_session_patrol(
        self,
        *,
        gid: str,
        trace_id: str,
        t0: float,
        state: GroupState,
        cfg: EffectiveGroupConfig,
        snapshot_seq: int,
    ) -> PatrolRunOutcome:
        """Run patrol inside the group's main AstrBot session to preserve Prefix/KV Cache."""
        agent_svc = getattr(self.context, "agent", None)
        if agent_svc is None or not hasattr(agent_svc, "run_turn"):
            self.debug_logger.warning(
                "patrol",
                "当前环境不支持 context.agent.run_turn，无法执行 shared_main_session 巡检",
                group_id=gid,
                trace_id=trace_id,
            )
            return PatrolRunOutcome(gid, trace_id, False, "agent_service_unavailable")

        read_res = await self.cache_store.read_messages(
            gid,
            only_unread=True,
            limit=cfg.default_read_limit,
            max_limit=cfg.max_read_limit,
        )
        if not read_res.messages:
            return PatrolRunOutcome(gid, trace_id, False, "no_unread_messages")

        img_mode = cfg.patrol_image_mode
        image_refs: list[tuple[str, str, int]] = []
        available_img_refs: list[tuple[str, str, int]] = []
        if img_mode == "always":
            image_refs = self._collect_unread_images(
                read_res.messages,
                enabled=True,
                max_images=cfg.patrol_max_images,
            )
        elif img_mode == "on_demand":
            available_img_refs = self._collect_unread_images(
                read_res.messages,
                enabled=True,
                max_images=50,
            )

        formatted_msgs = read_res.format_for_llm(max_chars=cfg.max_read_chars)
        guide = (cfg.shared_patrol_prompt or DEFAULT_SHARED_PATROL_PROMPT).strip()
        noreply_token = self.config_manager.global_config.noreply_token
        if noreply_token != "<NOREPLY>":
            guide = guide.replace("<NOREPLY>", noreply_token)
        image_note = ""
        if img_mode == "always" and image_refs:
            seq_list = ", ".join(f"seq=#{seq}" for _, _, seq in image_refs)
            image_note = f"\n[附带 {len(image_refs)} 张未读原图，按顺序对应 {seq_list}]"
        elif img_mode == "on_demand" and available_img_refs:
            unique_seqs = list(dict.fromkeys(seq for _, _, seq in available_img_refs))
            shown_seqs = ", ".join(f"seq=#{seq}" for seq in unique_seqs[-10:])
            image_note = (
                f"\n[未读消息含 {len(available_img_refs)} 张图片（{shown_seqs}），默认未展开原图；"
                "仅当群友明确喊你看图或就图片向你提问时才调用 view_group_image(seq=...) 查看，"
                "否则切勿主动看图或点评，如无其他需要参与的文字内容请直接调用 skip_reply 跳过]"
            )
        delta_prompt = f"{guide}{image_note}\n\n{formatted_msgs}"

        input_components: list[Any] = [PlainInput(text=delta_prompt)]
        for kind, ref, _seq in image_refs:
            if kind == "path":
                input_components.append(ImageInput(path=ref))
            else:
                input_components.append(ImageInput(url=ref))

        self.debug_logger.debug(
            "patrol",
            f"开始共用主会话巡检 (shared_main_session, unread={len(read_res.messages)}/{read_res.total_matching}, image_mode={img_mode}, images={len(image_refs)}, on_demand_imgs={len(available_img_refs)})",
            group_id=gid,
            trace_id=trace_id,
            payload={
                "mode": "shared_main_session",
                "image_mode": img_mode,
                "applied_limit": read_res.applied_limit,
                "has_more": read_res.has_more,
                "images_passed": len(image_refs),
                "images_available_on_demand": len(available_img_refs),
                "delta_preview": delta_prompt[:500],
            },
            is_prompt_payload=True,
        )

        prev_reply_epoch = state.last_bot_reply_epoch
        try:
            run = await agent_svc.run_turn(
                umo=state.umo,
                input_message=input_components,
                send_to_user=True,
                metadata={
                    "br_shared_patrol": True,
                    "br_group_id": gid,
                    "br_trace_id": trace_id,
                    "br_snapshot_seq": snapshot_seq,
                },
            )
            turn_result = await run.result()
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
            self.debug_logger.error(
                "llm_turn",
                f"共用主会话巡检执行异常 ({elapsed_ms}ms)，已保留未读游标: {exc}",
                group_id=gid,
                trace_id=trace_id,
                exc=exc,
            )
            return PatrolRunOutcome(
                gid, trace_id, True, f"error:{type(exc).__name__}", provider_id="main_session", elapsed_ms=elapsed_ms
            )

        status_val = str(getattr(turn_result, "status", "") or "").lower()
        turn_error = getattr(turn_result, "error", None)
        run_event = getattr(run, "_event", None)
        was_suppressed = bool(
            run_event is not None
            and hasattr(run_event, "get_extra")
            and run_event.get_extra("_br_noreply", False)
        )
        skip_reason = (
            str(run_event.get_extra("_br_skip_reason", "") or "")
            if run_event is not None and hasattr(run_event, "get_extra")
            else ""
        )

        if turn_error is not None or status_val.endswith("failed"):
            elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
            self.debug_logger.error(
                "llm_turn",
                f"共用主会话巡检失败 ({elapsed_ms}ms)，已保留未读游标不推进: {turn_error}",
                group_id=gid,
                trace_id=trace_id,
                payload={"status": status_val, "error": str(turn_error)},
            )
            return PatrolRunOutcome(
                gid, trace_id, True, "provider_error", provider_id="main_session", elapsed_ms=elapsed_ms
            )

        await self.cache_store.mark_read(gid, up_to_seq=snapshot_seq)
        st_after = await self.cache_store.get_group_state(gid)
        sent_count = 1 if (st_after is not None and st_after.last_bot_reply_epoch > prev_reply_epoch and not was_suppressed) else 0
        if sent_count == 0 and not was_suppressed:
            # Fallback detection if caller mocked run_turn without after_message_sent hook
            content_items = getattr(turn_result, "content", None) or ()
            if content_items and not (run_event is not None and hasattr(run_event, "is_stopped") and run_event.is_stopped()):
                sent_count = 1

        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        outcome_reason = "sent" if sent_count > 0 else ("skipped" if was_suppressed else "silent")
        self.debug_logger.debug(
            "llm_turn",
            f"共用主会话巡检完成 ({elapsed_ms}ms) reason={outcome_reason} sent={sent_count} suppressed={was_suppressed}",
            group_id=gid,
            trace_id=trace_id,
            payload={"status": status_val, "skip_reason": skip_reason},
        )
        return PatrolRunOutcome(
            group_id=gid,
            trace_id=trace_id,
            executed=True,
            reason=outcome_reason,
            provider_id="main_session",
            sent_count=sent_count,
            skipped=was_suppressed,
            skip_reason=skip_reason,
            elapsed_ms=elapsed_ms,
        )

    async def run_group_patrol(
        self,
        group_id: str,
        *,
        force: bool = False,
        bot_self_id: str = "bot",
        bot_self_name: str = "bot",
    ) -> PatrolRunOutcome:
        """Run one patrol cycle for `group_id`. Returns outcome without raising."""
        gid = str(group_id).strip()
        trace_id = self.debug_logger.new_trace_id()
        t0 = time.monotonic()

        state: GroupState | None = await self.cache_store.get_group_state(gid)
        if state is None:
            return PatrolRunOutcome(gid, trace_id, False, "group_not_in_cache")

        cfg = self.config_manager.get_group_config(gid)
        has_human_unread = await self.cache_store.has_human_unread(gid)

        if not force:
            decision = can_trigger_patrol(state, cfg, has_human_unread=has_human_unread)
            if not decision.allowed:
                self.debug_logger.debug(
                    "patrol",
                    f"前置检查跳过: {decision.reason}",
                    group_id=gid,
                    trace_id=trace_id,
                    payload={
                        "unread": state.unread_count,
                        "consecutive_bot_turns": state.consecutive_bot_turns,
                        "has_human_unread": has_human_unread,
                    },
                )
                return PatrolRunOutcome(gid, trace_id, False, decision.reason)

        snapshot_seq = state.last_seq
        if cfg.patrol_session_mode == "shared_main_session":
            return await self._run_shared_main_session_patrol(
                gid=gid,
                trace_id=trace_id,
                t0=t0,
                state=state,
                cfg=cfg,
                snapshot_seq=snapshot_seq,
            )

        provider_id = await self._resolve_provider_id(state.umo, cfg)
        if not provider_id:
            self.debug_logger.warning(
                "patrol",
                "未找到可用的巡检 LLM Provider，跳过本次巡检",
                group_id=gid,
                trace_id=trace_id,
            )
            return PatrolRunOutcome(gid, trace_id, False, "no_provider_available")
        tracker = PatrolTurnTracker(target_group_id=gid, trace_id=trace_id)
        system_prompt, prompt_meta = await build_patrol_system_prompt(self.context, state.umo, cfg)
        contexts = await self._load_optional_conversation_contexts(state.umo, cfg)
        extra_tools = self._collect_extra_tools(cfg)
        img_mode = cfg.patrol_image_mode
        toolset = build_patrol_toolset(
            context=self.context,
            cache_store=self.cache_store,
            config_manager=self.config_manager,
            debug_logger=self.debug_logger,
            tracker=tracker,
            target_group_id=gid,
            target_umo=state.umo,
            has_human_unread=has_human_unread,
            bot_self_id=bot_self_id,
            bot_self_name=bot_self_name,
            extra_tools=extra_tools,
            enable_view_image_tool=(img_mode == "on_demand"),
        )

        # Handle unread images according to patrol_image_mode (always / on_demand / off)
        iso_image_refs: list[tuple[str, str, int]] = []
        iso_available_imgs: list[tuple[str, str, int]] = []
        if img_mode in ("always", "on_demand"):
            unread_for_imgs = await self.cache_store.read_messages(
                gid,
                only_unread=True,
                limit=cfg.default_read_limit,
                max_limit=cfg.max_read_limit,
            )
            if img_mode == "always":
                iso_image_refs = self._collect_unread_images(
                    unread_for_imgs.messages,
                    enabled=True,
                    max_images=cfg.patrol_max_images,
                )
            else:
                iso_available_imgs = self._collect_unread_images(
                    unread_for_imgs.messages,
                    enabled=True,
                    max_images=50,
                )
        iso_image_urls = [ref for _, ref, _ in iso_image_refs]
        iso_img_note = ""
        if img_mode == "always" and iso_image_refs:
            seq_list = ", ".join(f"seq=#{seq}" for _, _, seq in iso_image_refs)
            iso_img_note = f"\n本次同时直接附带了 {len(iso_image_refs)} 张最新未读原图（对应 {seq_list}）。"
        elif img_mode == "on_demand" and iso_available_imgs:
            unique_seqs = list(dict.fromkeys(seq for _, _, seq in iso_available_imgs))
            shown_seqs = ", ".join(f"seq=#{seq}" for seq in unique_seqs[-10:])
            iso_img_note = (
                f"\n未读消息包含 {len(iso_available_imgs)} 张图片（{shown_seqs}），默认未展开原图；"
                "仅当群友明确喊你看图或就图片向你提问时才调用 view_group_image(seq=...) 查看，否则请勿主动看图或点评。"
            )

        user_prompt = (
            f"当前巡检目标群号：{gid}（未读消息数：{state.unread_count}，是否有@：{state.unread_has_mention}）。"
            f"{iso_img_note}\n"
            f"请先调用 read_group_messages(group_id=\"{gid}\") 查看最新聊天记录，"
            f"再自主决定调用 send_group_message 发言，或调用 skip_reply 保持沉默。"
        )

        self.debug_logger.debug(
            "patrol",
            f"开始自主巡检 provider={provider_id} mode={cfg.patrol_prompt_mode} image_mode={img_mode} unread={state.unread_count} images={len(iso_image_urls)} on_demand_imgs={len(iso_available_imgs)}",
            group_id=gid,
            trace_id=trace_id,
            payload={
                "provider_id": provider_id,
                "prompt_meta": prompt_meta,
                "image_mode": img_mode,
                "max_steps": cfg.patrol_max_steps,
                "default_read_limit": cfg.default_read_limit,
                "max_read_limit": cfg.max_read_limit,
                "images_passed": len(iso_image_urls),
                "images_available_on_demand": len(iso_available_imgs),
                "system_prompt_preview": system_prompt[:500],
            },
            is_prompt_payload=True,
        )

        try:
            wakeup_event = self._build_wakeup_event(state.umo, user_prompt)
            llm_resp = await self.context.tool_loop_agent(
                event=wakeup_event,
                chat_provider_id=provider_id,
                prompt=user_prompt,
                image_urls=iso_image_urls or None,
                tools=toolset,
                system_prompt=system_prompt,
                contexts=contexts or None,
                max_steps=cfg.patrol_max_steps,
            )
            resp_role = str(getattr(llm_resp, "role", "") or "").lower()
            final_text = str(getattr(llm_resp, "completion_text", "") or "")
            if resp_role == "err":
                elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                self.debug_logger.error(
                    "llm_turn",
                    f"巡检 LLM 返回错误状态 ({elapsed_ms}ms)，已保留未读游标不推进: {final_text[:300]}",
                    group_id=gid,
                    trace_id=trace_id,
                    payload={"provider_id": provider_id, "error_text": final_text[:500]},
                )
                return PatrolRunOutcome(
                    gid,
                    trace_id,
                    True,
                    "provider_error",
                    provider_id=provider_id,
                    elapsed_ms=elapsed_ms,
                )
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
            self.debug_logger.error(
                "llm_turn",
                f"巡检 LLM 执行异常 ({elapsed_ms}ms): {exc}",
                group_id=gid,
                trace_id=trace_id,
                exc=exc,
                payload={"provider_id": provider_id},
            )
            return PatrolRunOutcome(
                gid, trace_id, True, f"error:{type(exc).__name__}", provider_id=provider_id, elapsed_ms=elapsed_ms
            )

        # Advance cursor up to the snapshot we observed so processed messages aren't re-evaluated.
        await self.cache_store.mark_read(gid, up_to_seq=snapshot_seq)
        await self._sync_reply_to_conversation(state.umo, cfg, tracker)

        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        self.debug_logger.debug(
            "llm_turn",
            f"巡检完成 ({elapsed_ms}ms) sent={len(tracker.sent_messages)} skipped={tracker.skipped}",
            group_id=gid,
            trace_id=trace_id,
            payload={
                "provider_id": provider_id,
                "sent_count": len(tracker.sent_messages),
                "skipped": tracker.skipped,
                "skip_reason": tracker.skip_reason,
                "tool_events": tracker.tool_events,
                "final_text": final_text[:500],
            },
            is_prompt_payload=True,
        )
        return PatrolRunOutcome(
            group_id=gid,
            trace_id=trace_id,
            executed=True,
            reason="sent" if tracker.sent_messages else ("skipped" if tracker.skipped else "silent_no_tool"),
            provider_id=provider_id,
            sent_count=len(tracker.sent_messages),
            skipped=tracker.skipped,
            skip_reason=tracker.skip_reason,
            elapsed_ms=elapsed_ms,
        )
