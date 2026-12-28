"""Tests for prompt builder, patrol tools, AutonomousPatrolRunner, and PerGroupPatrolScheduler."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot_better_response.core.agent_runner import AutonomousPatrolRunner
from astrbot_better_response.core.config_manager import GroupConfigManager
from astrbot_better_response.core.debug_logger import PluginDebugLogger
from astrbot_better_response.core.prompt_builder import build_patrol_system_prompt
from astrbot_better_response.core.scheduler import PerGroupPatrolScheduler
from astrbot_better_response.storage.cache_store import SQLiteGroupCacheStore
from astrbot_better_response.storage.models import CachedMessage


class _FakePersonaMgr:
    def get_persona_v3_by_id(self, pid: str) -> dict[str, str] | None:
        if pid == "Arona":
            return {"name": "Arona", "prompt": "你是阿罗娜，乐观活泼。"}
        if pid == "Observer":
            return {"name": "Observer", "prompt": "你是冷静观察员。"}
        return None

    async def get_default_persona_v3(self, umo: str | None = None) -> dict[str, str]:
        return {"name": "Arona", "prompt": "你是阿罗娜，乐观活泼。"}


class _FakeConversations:
    def __init__(self) -> None:
        self.pairs: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def get_curr_conversation_id(self, umo: str) -> str:
        return f"cid-{umo}"

    async def get_conversation(self, umo: str, cid: str) -> Any:
        return type("_Conv", (), {"history": "[]"})()

    async def add_message_pair(self, cid: str, user_msg: dict[str, Any], assistant_msg: dict[str, Any]) -> None:
        self.pairs.append((cid, user_msg, assistant_msg))


@dataclass
class _FakeLLMResp:
    completion_text: str = ""
    role: str = "assistant"


class _FakeContext:
    def __init__(self, tool_script: Any) -> None:
        self.persona_manager = _FakePersonaMgr()
        self.conversations = _FakeConversations()
        self.sent_calls: list[tuple[str, Any]] = []
        self.agent_calls: list[dict[str, Any]] = []
        self._tool_script = tool_script

    async def get_using_provider_async(self, umo: str | None = None) -> Any:
        return type("_Prov", (), {"id": "openai-responses/qwen4-35b-a3b"})()

    async def send_message(self, session: str, message_chain: Any) -> bool:
        self.sent_calls.append((session, message_chain))
        return True

    async def tool_loop_agent(
        self,
        *,
        event: Any,
        chat_provider_id: str,
        prompt: str | None = None,
        tools: Any = None,
        system_prompt: str | None = None,
        contexts: Any = None,
        max_steps: int = 6,
        **kwargs: Any,
    ) -> _FakeLLMResp:
        self.agent_calls.append(
            {
                "chat_provider_id": chat_provider_id,
                "prompt": prompt,
                "system_prompt": system_prompt,
                "max_steps": max_steps,
                "tool_names": [t.name for t in tools.tools] if tools else [],
            }
        )
        return await self._tool_script(event, tools)


def test_prompt_builder_three_modes(tmp_path: Path) -> None:
    async def _run() -> None:
        ctx = _FakeContext(lambda _e, _t: asyncio.sleep(0))
        mgr = GroupConfigManager(
            {
                "patrol": {
                    "patrol_prompt_mode": "reuse_persona",
                    "patrol_custom_prompt": "自定义独立巡检规则。",
                }
            },
            tmp_path,
        )

        # 1. reuse_persona
        p1, m1 = await build_patrol_system_prompt(ctx, "default:GroupMessage:100", mgr.get_group_config("100"))
        assert "你是阿罗娜" in p1
        assert "自定义独立巡检规则" not in p1
        assert "send_group_message" in p1
        assert m1["persona_used"] == "Arona"

        # 2. custom
        mgr.set_group_override("100", "patrol_prompt_mode", "custom")
        p2, m2 = await build_patrol_system_prompt(ctx, "default:GroupMessage:100", mgr.get_group_config("100"))
        assert "你是阿罗娜" not in p2
        assert "自定义独立巡检规则" in p2
        assert m2["persona_used"] is None

        # 3. hybrid with custom persona override
        mgr.set_group_override("100", "patrol_prompt_mode", "hybrid")
        mgr.set_group_override("100", "patrol_persona_id", "Observer")
        p3, m3 = await build_patrol_system_prompt(ctx, "default:GroupMessage:100", mgr.get_group_config("100"))
        assert "你是冷静观察员" in p3
        assert "自定义独立巡检规则" in p3
        assert m3["persona_used"] == "Observer"

    asyncio.run(_run())


def test_patrol_runner_independent_provider_send_and_silent(tmp_path: Path) -> None:
    async def _run() -> None:
        store = SQLiteGroupCacheStore(tmp_path / "cache")
        await store.initialize()
        dlog = PluginDebugLogger(tmp_path / "logs", enabled=True)
        mgr = GroupConfigManager(
            {
                "patrol": {
                    "patrol_session_mode": "isolated_provider",
                    "patrol_provider_id": "openai/gpt-4o-mini",
                    "sync_patrol_to_conversation": True,
                },
                "cache": {"default_read_limit": 2, "max_read_limit": 3},
                "guard": {"min_reply_interval_seconds": 0, "max_sends_per_turn": 1},
            },
            tmp_path,
        )
        try:
            # Seed 5 unread messages
            for i in range(1, 6):
                await store.append_message(
                    CachedMessage(
                        group_id="100",
                        umo="default:GroupMessage:100",
                        sender_id=f"u{i}",
                        sender_name=f"群友{i}",
                        role="user",
                        text=f"聊聊游戏-{i}",
                        ts="2026-12-24T18:00:00+08:00",
                        epoch=1000.0 + i,
                        msg_id=f"msg-{i}",
                    )
                )

            # Case 1: LLM calls read_group_messages(limit=99 -> clamped to 3) + send_group_message x2 (2nd blocked)
            async def script_speak(event: Any, tools: Any) -> _FakeLLMResp:
                read_tool = tools.get_tool("read_group_messages")
                send_tool = tools.get_tool("send_group_message")
                read_out = await read_tool.handler(event, group_id="100", limit=99, only_unread=True)
                assert "返回 3/5 条（limit=3）" in read_out
                assert "has_more=true" in read_out

                res1 = await send_tool.handler(
                    event,
                    group_id="100",
                    text="我也想一起玩！",
                    reply_to_msg_id="msg-5",
                    at_user_id="u5",
                )
                assert "发送成功" in res1
                # Second send exceeds max_sends_per_turn=1
                res2 = await send_tool.handler(event, group_id="100", text="刷屏测试")
                assert "发送被拦截" in res2
                return _FakeLLMResp(completion_text="已完成发言")

            ctx_speak = _FakeContext(script_speak)
            runner = AutonomousPatrolRunner(
                context=ctx_speak, cache_store=store, config_manager=mgr, debug_logger=dlog
            )
            outcome = await runner.run_group_patrol("100")

            assert outcome.executed is True
            assert outcome.provider_id == "openai/gpt-4o-mini"  # Isolated from main provider!
            assert outcome.sent_count == 1
            assert len(ctx_speak.sent_calls) == 1
            sent_umo, sent_chain = ctx_speak.sent_calls[0]
            assert sent_umo == "default:GroupMessage:100"
            assert [type(c).__name__ for c in sent_chain.chain] == ["Reply", "At", "Plain"]
            assert len(ctx_speak.conversations.pairs) == 1  # Synced because bot spoke

            # Verify bot's self message was written back to SQLite cache & cursor advanced
            st_after = await store.get_group_state("100")
            assert st_after is not None
            assert st_after.last_seq == 6
            assert st_after.unread_count == 0

            # Case 2: New unread message, LLM decides to stay silent via skip_reply
            await store.append_message(
                CachedMessage(
                    group_id="100",
                    umo="default:GroupMessage:100",
                    sender_id="u9",
                    sender_name="路人",
                    role="user",
                    text="哈哈哈",
                    ts="2026-12-24T18:05:00+08:00",
                    epoch=2000.0,
                )
            )

            async def script_silent(event: Any, tools: Any) -> _FakeLLMResp:
                skip_tool = tools.get_tool("skip_reply")
                await skip_tool.handler(event, group_id="100", reason="只是哈哈，无需插话")
                return _FakeLLMResp(completion_text="保持沉默")

            ctx_silent = _FakeContext(script_silent)
            runner_silent = AutonomousPatrolRunner(
                context=ctx_silent, cache_store=store, config_manager=mgr, debug_logger=dlog
            )
            out_silent = await runner_silent.run_group_patrol("100")
            assert out_silent.executed is True
            assert out_silent.sent_count == 0
            assert out_silent.skipped is True
            assert len(ctx_silent.sent_calls) == 0  # Zero messages sent to QQ
            assert len(ctx_silent.conversations.pairs) == 0  # Zero silent pollution in native conversations!

            # Case 3: No unread messages -> zero LLM call
            out_empty = await runner_silent.run_group_patrol("100")
            assert out_empty.executed is False
            assert out_empty.reason == "no_unread_messages"
            assert len(ctx_silent.agent_calls) == 1  # Still 1 (not called again)

            # Case 4: Provider error (role='err') must NOT advance unread cursor
            await store.append_message(
                CachedMessage(
                    group_id="100",
                    umo="default:GroupMessage:100",
                    sender_id="u10",
                    sender_name="测试员",
                    role="user",
                    text="新消息不应被吞",
                    ts="2026-12-24T18:10:00+08:00",
                    epoch=3000.0,
                )
            )
            ctx_err = _FakeContext(
                lambda _e, _t: asyncio.sleep(0, result=_FakeLLMResp(completion_text="404 model not found", role="err"))
            )
            runner_err = AutonomousPatrolRunner(
                context=ctx_err, cache_store=store, config_manager=mgr, debug_logger=dlog
            )
            out_err = await runner_err.run_group_patrol("100")
            assert out_err.reason == "provider_error"
            st_err = await store.get_group_state("100")
            assert st_err is not None and st_err.unread_count == 1
        finally:
            await store.close()

    asyncio.run(_run())


def test_per_group_scheduler_independent_intervals_and_reschedule(tmp_path: Path) -> None:
    async def _run() -> None:
        store = SQLiteGroupCacheStore(tmp_path / "cache")
        await store.initialize()
        dlog = PluginDebugLogger(tmp_path / "logs", enabled=False)
        mgr = GroupConfigManager(
            {
                "patrol": {
                    "patrol_session_mode": "isolated_provider",
                    "patrol_interval_seconds": 100,
                    "patrol_jitter_seconds": 0,
                    "patrol_provider_id": "openai/gpt-4o-mini",
                },
                "guard": {"min_reply_interval_seconds": 0},
            },
            tmp_path,
        )
        mgr.set_group_override("100", "patrol_interval_seconds", 20)
        mgr.set_group_override("200", "patrol_interval_seconds", 120)

        try:
            for gid in ("100", "200"):
                await store.append_message(
                    CachedMessage(
                        group_id=gid,
                        umo=f"default:GroupMessage:{gid}",
                        sender_id="u1",
                        sender_name="Alice",
                        role="user",
                        text="hi",
                        ts="2026-12-24T18:00:00+08:00",
                        epoch=1000.0,
                    )
                )

            async def noop_script(_event: Any, _tools: Any) -> _FakeLLMResp:
                return _FakeLLMResp(completion_text="silent")

            ctx = _FakeContext(noop_script)
            runner = AutonomousPatrolRunner(
                context=ctx, cache_store=store, config_manager=mgr, debug_logger=dlog
            )
            sched = PerGroupPatrolScheduler(
                cache_store=store,
                config_manager=mgr,
                patrol_runner=runner,
                debug_logger=dlog,
            )
            mgr.set_on_group_changed(sched.reschedule_group)

            # First tick registers next_patrol_at for both groups (t=1000 -> g100@1020, g200@1120)
            out0 = await sched.tick_once(now=1000.0)
            assert out0 == []

            # At t=1025, only group 100 triggers!
            out1 = await sched.tick_once(now=1025.0)
            assert [o.group_id for o in out1] == ["100"]

            # Dynamically lower group 200 interval to 10s -> reschedules from current time
            new_due = sched.reschedule_group("200", now=1030.0)
            assert new_due == 1040.0 or new_due == 1150.0  # before override it was 120
            mgr.set_group_override("200", "patrol_interval_seconds", 10)
            new_due2 = sched.reschedule_group("200", now=1030.0)
            assert new_due2 == 1040.0

            out2 = await sched.tick_once(now=1041.0)
            assert [o.group_id for o in out2] == ["200"]

            # Setting patrol_interval_seconds=0 disables periodic timer for group 200
            mgr.set_group_override("200", "patrol_interval_seconds", 0)
            assert sched.reschedule_group("200", now=1050.0) is None
            assert sched.get_next_patrol_remaining("200", now=1050.0) is None
            await store.append_message(
                CachedMessage(
                    group_id="200",
                    umo="default:GroupMessage:200",
                    sender_id="u2",
                    sender_name="Bob",
                    role="user",
                    text="timer disabled",
                    ts="2026-12-24T21:25:00+08:00",
                    epoch=1060.0,
                )
            )
            out3 = await sched.tick_once(now=2000.0)
            assert [o.group_id for o in out3 if o.group_id == "200"] == []
        finally:
            await store.close()

    asyncio.run(_run())


def test_tool_parameters_conform_to_json_schema(tmp_path: Path) -> None:
    """Ensure all registered FunctionTool parameter schemas are valid JSON Schema objects."""
    from astrbot_better_response.tools.group_tools import PatrolTurnTracker, build_patrol_toolset

    store = SQLiteGroupCacheStore(tmp_path / "cache")
    mgr = GroupConfigManager({}, tmp_path)
    dlog = PluginDebugLogger(tmp_path / "logs", enabled=False)
    tracker = PatrolTurnTracker(target_group_id="100", trace_id="t1")
    ts = build_patrol_toolset(
        context=_FakeContext(lambda _e, _t: asyncio.sleep(0)),
        cache_store=store,
        config_manager=mgr,
        debug_logger=dlog,
        tracker=tracker,
        target_group_id="100",
        target_umo="default:GroupMessage:100",
        has_human_unread=True,
        enable_view_image_tool=True,
    )
    assert {t.name for t in ts.tools} == {
        "list_group_caches",
        "read_group_messages",
        "send_group_message",
        "skip_reply",
        "view_group_image",
    }
    for tool in ts.tools:
        assert tool.parameters["type"] == "object"
        assert isinstance(tool.parameters["properties"], dict)
        assert isinstance(tool.parameters["required"], list)
        for req_key in tool.parameters["required"]:
            assert req_key in tool.parameters["properties"]


def test_shared_main_session_patrol_speaks_skips_and_preserves_cursor_on_error(tmp_path: Path) -> None:
    class _FakeRunEvent:
        def __init__(self, suppressed: bool = False, skip_reason: str = "") -> None:
            self._extras: dict[str, Any] = {
                "_br_noreply": suppressed,
                "_br_skip_reason": skip_reason,
            }
            self._stopped = suppressed

        def get_extra(self, key: str, default: Any = None) -> Any:
            return self._extras.get(key, default)

        def is_stopped(self) -> bool:
            return self._stopped

    class _FakeAgentRun:
        def __init__(self, event: _FakeRunEvent, result_obj: Any) -> None:
            self._event = event
            self._result = result_obj

        async def result(self) -> Any:
            return self._result

    class _FakeAgentService:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.next_behavior: tuple[bool, str, Any] = (False, "", None)

        async def run_turn(
            self,
            *,
            umo: str,
            input_message: Any,
            send_to_user: bool = True,
            metadata: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> _FakeAgentRun:
            self.calls.append(
                {
                    "umo": umo,
                    "text": input_message[0].text,
                    "input_message": list(input_message),
                    "send_to_user": send_to_user,
                    "metadata": metadata,
                }
            )
            suppressed, reason, err = self.next_behavior
            ev = _FakeRunEvent(suppressed=suppressed, skip_reason=reason)
            res = type(
                "_TurnResult",
                (),
                {
                    "status": "failed" if err else "completed",
                    "error": err,
                    "content": () if suppressed or err else ("hello",),
                },
            )()
            return _FakeAgentRun(ev, res)

    async def _run() -> None:
        store = SQLiteGroupCacheStore(tmp_path / "cache")
        await store.initialize()
        dlog = PluginDebugLogger(tmp_path / "logs", enabled=True)
        mgr = GroupConfigManager(
            {
                "patrol": {"patrol_session_mode": "shared_main_session"},
                "cache": {"default_read_limit": 2, "max_read_limit": 2},
                "guard": {"min_reply_interval_seconds": 0},
            },
            tmp_path,
        )
        ctx = _FakeContext(lambda _e, _t: asyncio.sleep(0))
        ctx.agent = _FakeAgentService()
        runner = AutonomousPatrolRunner(
            context=ctx, cache_store=store, config_manager=mgr, debug_logger=dlog
        )
        try:
            for i in range(1, 4):
                await store.append_message(
                    CachedMessage(
                        group_id="100",
                        umo="default:GroupMessage:100",
                        sender_id=f"u{i}",
                        sender_name=f"群友{i}",
                        role="user",
                        text=f"共享巡检测试-{i}",
                        ts="2026-12-24T21:10:00+08:00",
                        epoch=1000.0 + i,
                    )
                )

            # 1. Silent via skip_reply / <NOREPLY>
            ctx.agent.next_behavior = (True, "无关闲聊", None)
            out1 = await runner.run_group_patrol("100")
            assert out1.executed is True
            assert out1.provider_id == "main_session"
            assert out1.reason == "skipped"
            assert out1.sent_count == 0
            assert out1.skipped is True
            assert ctx.agent.calls[0]["send_to_user"] is True
            assert "返回 2/3 条（limit=2）" in ctx.agent.calls[0]["text"]
            assert ctx.agent.calls[0]["metadata"]["br_shared_patrol"] is True
            st1 = await store.get_group_state("100")
            assert st1 is not None and st1.unread_count == 0

            # 2. Speaks
            await store.append_message(
                CachedMessage(
                    group_id="100",
                    umo="default:GroupMessage:100",
                    sender_id="u4",
                    sender_name="群友4",
                    role="user",
                    text="谁知道明天放不放假？",
                    ts="2026-12-24T21:11:00+08:00",
                    epoch=1100.0,
                )
            )
            ctx.agent.next_behavior = (False, "", None)
            out2 = await runner.run_group_patrol("100")
            assert out2.reason == "sent"
            assert out2.sent_count == 1
            st2 = await store.get_group_state("100")
            assert st2 is not None and st2.unread_count == 0

            # 3. Error preserves unread cursor
            await store.append_message(
                CachedMessage(
                    group_id="100",
                    umo="default:GroupMessage:100",
                    sender_id="u5",
                    sender_name="群友5",
                    role="user",
                    text="这条出错时不能吞掉",
                    ts="2026-12-24T21:12:00+08:00",
                    epoch=1200.0,
                )
            )
            ctx.agent.next_behavior = (False, "", "backend timeout")
            out3 = await runner.run_group_patrol("100")
            assert out3.reason == "provider_error"
            st3 = await store.get_group_state("100")
            assert st3 is not None and st3.unread_count == 1
        finally:
            await store.close()

    asyncio.run(_run())


def test_shared_main_session_image_modes_always_on_demand_off(tmp_path: Path) -> None:
    import base64

    from astrbot_better_response.tools.group_tools import build_view_group_image_tool

    class _FakeRunEvent:
        def __init__(self) -> None:
            self._extras: dict[str, Any] = {}

        def get_extra(self, key: str, default: Any = None) -> Any:
            return self._extras.get(key, default)

        def set_extra(self, key: str, value: Any) -> None:
            self._extras[key] = value

        def is_stopped(self) -> bool:
            return False

    class _FakeAgentRun:
        def __init__(self) -> None:
            self._event = _FakeRunEvent()

        async def result(self) -> Any:
            return type("_Res", (), {"status": "completed", "error": None, "content": ("seen",)})()

    class _CaptureAgentService:
        def __init__(self) -> None:
            self.inputs: list[list[Any]] = []

        async def run_turn(self, *, umo: str, input_message: Any, **kwargs: Any) -> _FakeAgentRun:
            self.inputs.append(list(input_message))
            return _FakeAgentRun()

    async def _run() -> None:
        store = SQLiteGroupCacheStore(tmp_path / "cache")
        await store.initialize()
        dlog = PluginDebugLogger(tmp_path / "logs", enabled=True)
        mgr = GroupConfigManager(
            {
                "patrol": {
                    "patrol_session_mode": "shared_main_session",
                    "patrol_image_mode": "always",
                    "patrol_max_images": 2,
                },
                "guard": {"min_reply_interval_seconds": 0},
            },
            tmp_path,
        )
        ctx = _FakeContext(lambda _e, _t: asyncio.sleep(0))
        ctx.agent = _CaptureAgentService()
        runner = AutonomousPatrolRunner(
            context=ctx, cache_store=store, config_manager=mgr, debug_logger=dlog
        )
        try:
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"fake-png-content"
            img1 = tmp_path / "img1.png"
            img2 = tmp_path / "img2.png"
            img1.write_bytes(png_bytes)
            img2.write_bytes(png_bytes)

            await store.append_message(
                CachedMessage(
                    group_id="100",
                    umo="default:GroupMessage:100",
                    sender_id="u1",
                    sender_name="A",
                    role="user",
                    text="",
                    ts="2026-12-25T08:50:01+08:00",
                    epoch=1001.0,
                    media=[{"type": "image", "caption": "", "path": str(img1)}],
                )
            )
            await store.append_message(
                CachedMessage(
                    group_id="100",
                    umo="default:GroupMessage:100",
                    sender_id="u2",
                    sender_name="B",
                    role="user",
                    text="",
                    ts="2026-12-25T08:50:02+08:00",
                    epoch=1002.0,
                    media=[{"type": "image", "caption": "", "path": str(img2)}],
                )
            )
            await store.append_message(
                CachedMessage(
                    group_id="100",
                    umo="default:GroupMessage:100",
                    sender_id="u3",
                    sender_name="C",
                    role="user",
                    text="看图",
                    ts="2026-12-25T08:50:03+08:00",
                    epoch=1003.0,
                    media=[{"type": "image", "caption": "", "url": "https://example.com/pic3.jpg"}],
                )
            )

            # 1. always mode: 1 PlainInput + 2 newest ImageInputs (img2 path + pic3 url; img1 dropped due to cap=2)
            await runner.run_group_patrol("100")
            assert len(ctx.agent.inputs) == 1
            parts = ctx.agent.inputs[0]
            assert len(parts) == 3
            assert "附带 2 张未读原图" in parts[0].text
            assert "[纯图片(无配文)]" in parts[0].text
            assert "[图片]" in parts[0].text
            assert parts[1].path == str(img2) and parts[1].url is None
            assert parts[2].url == "https://example.com/pic3.jpg" and parts[2].path is None

            # 2. on_demand mode: only PlainInput (NO auto ImageInput), hints view_group_image(seq=...)
            mgr.set_group_override("100", "patrol_image_mode", "on_demand")
            saved_img_msg, _ = await store.append_message(
                CachedMessage(
                    group_id="100",
                    umo="default:GroupMessage:100",
                    sender_id="u4",
                    sender_name="D",
                    role="user",
                    text="",
                    ts="2026-12-25T08:50:04+08:00",
                    epoch=1004.0,
                    media=[{"type": "image", "caption": "", "path": str(img1)}],
                )
            )
            await runner.run_group_patrol("100")
            assert len(ctx.agent.inputs[1]) == 1
            assert "view_group_image" in ctx.agent.inputs[1][0].text
            assert f"seq=#{saved_img_msg.seq}" in ctx.agent.inputs[1][0].text

            # Test view_group_image tool directly: returns CallToolResult with ImageContent & respects max limit
            view_tool = build_view_group_image_tool(
                cache_store=store,
                config_manager=mgr,
                debug_logger=dlog,
                default_group_id="100",
            )
            ev = _FakeRunEvent()
            res1 = await view_tool.handler(ev, seq=saved_img_msg.seq)
            assert hasattr(res1, "content") and len(res1.content) == 2
            assert res1.content[1].type == "image"
            mime_val = getattr(res1.content[1], "mimeType", None) or getattr(res1.content[1], "mime_type", None)
            assert mime_val == "image/png"
            assert base64.b64decode(res1.content[1].data) == png_bytes

            # 2nd view succeeds (max=2), 3rd hits per-turn cap
            res2 = await view_tool.handler(ev, seq=saved_img_msg.seq)
            assert hasattr(res2, "content")
            res3 = await view_tool.handler(ev, seq=saved_img_msg.seq)
            assert isinstance(res3, str) and "达到单轮上限" in res3

            # Non-existent seq returns clear error string
            res_missing = await view_tool.handler(_FakeRunEvent(), seq=99999)
            assert isinstance(res_missing, str) and "未找到" in res_missing

            # 3. off mode: only PlainInput, NO ImageInput and NO view_group_image hint
            mgr.set_group_override("100", "patrol_image_mode", "off")
            await store.append_message(
                CachedMessage(
                    group_id="100",
                    umo="default:GroupMessage:100",
                    sender_id="u5",
                    sender_name="E",
                    role="user",
                    text="又一张",
                    ts="2026-12-25T08:50:05+08:00",
                    epoch=1005.0,
                    media=[{"type": "image", "caption": "", "path": str(img1)}],
                )
            )
            await runner.run_group_patrol("100")
            assert len(ctx.agent.inputs[2]) == 1
            assert "view_group_image" not in ctx.agent.inputs[2][0].text
            assert "附带" not in ctx.agent.inputs[2][0].text
        finally:
            await store.close()

    asyncio.run(_run())

