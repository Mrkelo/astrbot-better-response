"""Tests for <NOREPLY> matcher, main plugin routing, priority hooks, and /br commands."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot_better_response.core.noreply import should_suppress_reply
from astrbot_better_response.main import BetterResponsePlugin, MessageType


@dataclass
class _Plain:
    text: str


@dataclass
class _At:
    qq: str


@dataclass
class _Reply:
    id: str


@dataclass
class _Result:
    chain: list[Any] = field(default_factory=list)


class _MockEvent:
    def __init__(
        self,
        *,
        group_id: str = "123456789",
        sender_id: str = "100001",
        sender_name: str = "小明",
        self_id: str = "999999",
        text: str = "大家好",
        is_at_or_wake: bool = False,
        components: list[Any] | None = None,
        parsed_params: dict[str, Any] | None = None,
        msg_id: str = "m100",
    ) -> None:
        self._group_id = group_id
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._self_id = self_id
        self.message_str = text
        self.unified_msg_origin = f"default:GroupMessage:{group_id}"
        self.is_at_or_wake_command = is_at_or_wake
        self._components = components if components is not None else [_Plain(text)]
        self._extras: dict[str, Any] = {}
        if parsed_params:
            self._extras["handlers_parsed_params"] = parsed_params
        self._stopped = False
        self._has_send_oper = False
        self._result: _Result | None = None
        self.message_obj = type("_MsgObj", (), {"message_id": msg_id})()

    def get_message_type(self) -> str:
        return MessageType.GROUP_MESSAGE

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def get_self_id(self) -> str:
        return self._self_id

    def get_messages(self) -> list[Any]:
        return list(self._components)

    def get_extra(self, key: str, default: Any = None) -> Any:
        return self._extras.get(key, default)

    def set_extra(self, key: str, value: Any) -> None:
        self._extras[key] = value

    def stop_event(self) -> None:
        self._stopped = True

    def is_stopped(self) -> bool:
        return self._stopped

    def set_result(self, res: _Result) -> None:
        self._result = res

    def get_result(self) -> _Result | None:
        return self._result

    def clear_result(self) -> None:
        self._result = None

    def plain_result(self, text: str) -> str:
        return text


class _DummyReq:
    def __init__(self, system_prompt: str = "基础人设", func_tool: Any = None) -> None:
        self.system_prompt = system_prompt
        self.func_tool = func_tool


class _DummyResp:
    def __init__(self, completion_text: str) -> None:
        self.completion_text = completion_text


class _DummyContext:
    def get_config(self, umo: str | None = None) -> dict[str, Any]:
        return {"provider_ltm_settings": {"active_reply": {"enable": True}}}


def test_noreply_matcher_variants() -> None:
    assert should_suppress_reply("<NOREPLY>", mode="strict") is True
    assert should_suppress_reply("[NOREPLY]", mode="strict") is True
    assert should_suppress_reply("[NO_REPLY]", mode="strict") is True
    assert should_suppress_reply("【NOREPLY】", mode="strict") is True
    assert should_suppress_reply("  `<noreply>`  ", mode="strict") is True
    assert should_suppress_reply("```\n<NO_REPLY>\n```", mode="strict") is True
    assert should_suppress_reply("好的没问题", mode="strict") is False
    assert should_suppress_reply("思考后决定 <NOREPLY>", mode="strict") is False
    assert should_suppress_reply("思考后决定 <NOREPLY>", mode="contains") is True
    assert should_suppress_reply("[NOREPLY]", mode="contains") is True
    assert should_suppress_reply("决定保持沉默 [NO-REPLY]", mode="contains") is True
    assert should_suppress_reply("【no_reply】", mode="contains") is True
    assert should_suppress_reply("正常回复内容", mode="contains") is False
    assert should_suppress_reply("no reply needed here", mode="contains") is False


def test_routing_direct_wake_and_noreply_suppression_end_to_end(tmp_path: Path) -> None:
    async def _run() -> None:
        plugin = BetterResponsePlugin(
            _DummyContext(),
            config={
                "routing": {"enabled": True},
                "noreply": {"noreply_token": "<NOREPLY>", "noreply_match_mode": "contains"},
                "debug": {"debug_mode": True},
            },
            data_dir=tmp_path,
        )
        await plugin.initialize()
        try:
            # 0. Startup check logged active_reply warning
            assert any("active_reply" in line for line in plugin.debug_logger.tail(20))

            # 1. Command passes through untouched and is NOT stopped or cached
            cmd_ev = _MockEvent(text="/help", parsed_params={"builtin_help": {}})
            await plugin.on_group_message(cmd_ev)
            assert cmd_ev.is_stopped() is False
            assert await plugin.cache_store.get_group_state("123456789") is None

            # 2. Normal group message is cached AND stopped (no forced reply!)
            normal_ev = _MockEvent(text="今晚吃什么", is_at_or_wake=False)
            await plugin.on_group_message(normal_ev)
            assert normal_ev.is_stopped() is True
            st = await plugin.cache_store.get_group_state("123456789")
            assert st is not None and st.unread_count == 1

            # 3. Direct @Bot message is cached AND NOT stopped (flows to native direct reply)
            wake_ev = _MockEvent(
                text="阿罗娜 帮我看看",
                is_at_or_wake=True,
                components=[_At(qq="999999"), _Plain("阿罗娜 帮我看看")],
            )
            await plugin.on_group_message(wake_ev)
            assert wake_ev.is_stopped() is False

            # 3a. on_llm_request injects <NOREPLY> instruction + view_group_image (default on_demand)
            req = _DummyReq("你是阿罗娜")
            await plugin.on_llm_request_inject_noreply(wake_ev, req)
            assert "<NOREPLY>" in req.system_prompt
            assert req.func_tool is not None
            assert req.func_tool.get_tool("view_group_image") is not None

            # Switching patrol_image_mode to off stops injecting view_group_image
            plugin.config_manager.set_group_override("123456789", "patrol_image_mode", "off")
            req_off = _DummyReq("你是阿罗娜")
            await plugin.on_llm_request_inject_noreply(wake_ev, req_off)
            assert req_off.func_tool is not None
            assert req_off.func_tool.get_tool("view_group_image") is None
            plugin.config_manager.reset_group_override("123456789", "patrol_image_mode")

            # 3b. If LLM outputs <NOREPLY>, on_llm_response + on_decorating_result suppress completely
            resp_silent = _DummyResp("  <NOREPLY>  ")
            await plugin.on_llm_response_check_noreply(wake_ev, resp_silent)
            assert resp_silent.completion_text == ""
            assert wake_ev.get_extra("_br_noreply") is True

            wake_ev.set_result(_Result(chain=[_Plain("<NOREPLY>")]))
            await plugin.on_decorating_result_suppress(wake_ev)
            assert wake_ev.get_result() is None
            assert wake_ev.is_stopped() is True

            # 4. Direct @Bot normal reply is NOT suppressed and written back as role='self'
            wake_ev2 = _MockEvent(text="阿罗娜 早安", is_at_or_wake=True)
            await plugin.on_group_message(wake_ev2)
            resp_ok = _DummyResp("老师早安呀！")
            await plugin.on_llm_response_check_noreply(wake_ev2, resp_ok)
            assert resp_ok.completion_text == "老师早安呀！"
            wake_ev2.set_result(_Result(chain=[_Plain("老师早安呀！")]))
            await plugin.on_decorating_result_suppress(wake_ev2)
            assert wake_ev2.is_stopped() is False
            await plugin.after_direct_message_sent(wake_ev2)

            all_msgs = await plugin.cache_store.read_messages("123456789", only_unread=False, limit=20)
            assert all_msgs.messages[-1].role == "self"
            assert all_msgs.messages[-1].text == "老师早安呀！"

            # 5. Test /br group set + /br debug commands
            set_ev = _MockEvent(
                text="/br group set 123456789 patrol_provider_id openai/gpt-4o-mini"
            )
            out_set = [msg async for msg in plugin.cmd_group(set_ev)]
            assert "openai/gpt-4o-mini" in out_set[0]
            assert plugin.config_manager.get_group_config("123456789").patrol_provider_id == "openai/gpt-4o-mini"

            prompt_ev = _MockEvent(
                text="/br group prompt 123456789 你是本群专属 独立观察员"
            )
            out_prompt = [msg async for msg in plugin.cmd_group(prompt_ev)]
            assert "patrol_custom_prompt" in out_prompt[0]
            assert (
                plugin.config_manager.get_group_config("123456789").patrol_custom_prompt
                == "你是本群专属 独立观察员"
            )

            dbg_tail_ev = _MockEvent(text="/br debug tail 5")
            out_tail = [msg async for msg in plugin.cmd_debug(dbg_tail_ev, action="tail", lines=5)]
            assert len(out_tail) == 1 and "better_response" not in out_tail[0] or "{" in out_tail[0]
        finally:
            await plugin.terminate()

    asyncio.run(_run())


def test_direct_skip_reply_tool_toggle_and_suppression(tmp_path: Path) -> None:
    from astrbot_better_response.tools.group_tools import FunctionTool, ToolSet

    async def _run() -> None:
        plugin = BetterResponsePlugin(
            _DummyContext(),
            config={
                "routing": {"enabled": True},
                "noreply": {
                    "enable_skip_reply_tool": True,
                    "inject_noreply_prompt": True,
                },
                "debug": {"debug_mode": True},
            },
            data_dir=tmp_path,
        )
        await plugin.initialize()
        try:
            # 1. With toggle ON: skip_reply tool & prompt injected without mutating original ToolSet
            original_ts = ToolSet()
            original_ts.add_tool(
                FunctionTool(
                    name="existing_tool",
                    description="demo",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
            ev = _MockEvent(text="阿罗娜 随便聊聊", is_at_or_wake=True)
            await plugin.on_group_message(ev)
            req = _DummyReq("你是阿罗娜", func_tool=original_ts)
            await plugin.on_llm_request_inject_noreply(ev, req)

            assert original_ts.get_tool("skip_reply") is None  # original untouched
            assert req.func_tool is not None
            skip_tool = req.func_tool.get_tool("skip_reply")
            assert skip_tool is not None
            assert req.func_tool.get_tool("existing_tool") is not None
            assert "skip_reply" in req.system_prompt

            # Invoking skip_reply forces suppression even if model later outputs ordinary text!
            tool_out = await skip_tool.handler(ev, reason="对方只是客套")
            assert "已记录跳过本轮回复" in tool_out
            assert ev.get_extra("_br_noreply") is True

            resp = _DummyResp("好的那我就不打扰啦")
            await plugin.on_llm_response_check_noreply(ev, resp)
            assert resp.completion_text == ""
            ev.set_result(_Result(chain=[_Plain("好的那我就不打扰啦")]))
            await plugin.on_decorating_result_suppress(ev)
            assert ev.get_result() is None
            assert ev.is_stopped() is True

            # 2. Toggle OFF per-group -> skip_reply tool & tool prompt are NOT injected
            plugin.config_manager.set_group_override("123456789", "enable_skip_reply_tool", False)
            ev2 = _MockEvent(text="阿罗娜 你好", is_at_or_wake=True)
            await plugin.on_group_message(ev2)
            req2 = _DummyReq("你是阿罗娜", func_tool=original_ts)
            await plugin.on_llm_request_inject_noreply(ev2, req2)
            assert req2.func_tool.get_tool("skip_reply") is None
            assert req2.func_tool.get_tool("view_group_image") is not None
            assert original_ts.get_tool("view_group_image") is None
            assert "skip_reply" not in req2.system_prompt

            # With patrol_image_mode also off, func_tool stays untouched (no clone needed)
            plugin.config_manager.set_group_override("123456789", "patrol_image_mode", "off")
            req2_off = _DummyReq("你是阿罗娜", func_tool=original_ts)
            await plugin.on_llm_request_inject_noreply(ev2, req2_off)
            assert req2_off.func_tool is original_ts
            plugin.config_manager.reset_group_override("123456789", "patrol_image_mode")

            # 3. AgentWakeupEvent (empty get_group_id, session_id + agent_metadata) is handled identically
            # Even when persona system_prompt already mentions <NOREPLY> / skip_reply, plugin prompts MUST still inject once!
            plugin.config_manager.set_group_override("123456789", "enable_skip_reply_tool", True)
            wakeup_ev = _MockEvent(group_id="", text="[群聊巡检审核]", is_at_or_wake=False)
            wakeup_ev.unified_msg_origin = "default:GroupMessage:123456789"
            wakeup_ev.session = type("_Sess", (), {"session_id": "123456789"})()
            wakeup_ev.set_extra(
                "agent_metadata",
                {"br_shared_patrol": True, "br_group_id": "123456789", "br_trace_id": "wake123"},
            )
            req3 = _DummyReq("你是阿罗娜，满三次警告后可调用 skip_reply 或输出 <NOREPLY>。", func_tool=original_ts)
            await plugin.on_llm_request_inject_noreply(wakeup_ev, req3)
            assert req3.func_tool.get_tool("skip_reply") is not None
            assert plugin.config_manager.global_config.direct_noreply_prompt.strip() in req3.system_prompt
            assert plugin.config_manager.global_config.skip_reply_tool_prompt.strip() in req3.system_prompt
            # Re-running hook on same request must NOT duplicate
            sys_once = req3.system_prompt
            await plugin.on_llm_request_inject_noreply(wakeup_ev, req3)
            assert req3.system_prompt == sys_once
            resp3 = _DummyResp("<NOREPLY>")
            await plugin.on_llm_response_check_noreply(wakeup_ev, resp3)
            assert resp3.completion_text == ""
            # Stopped right in on_llm_response so session._finish_turn skips save_agent_history()!
            assert wakeup_ev.is_stopped() is True
        finally:
            await plugin.terminate()

    asyncio.run(_run())


def test_unread_threshold_triggers_early_patrol_with_dedup(tmp_path: Path) -> None:
    from astrbot_better_response.core.agent_runner import PatrolRunOutcome

    async def _run() -> None:
        plugin = BetterResponsePlugin(
            _DummyContext(),
            config={
                "routing": {"enabled": True},
                "patrol": {
                    "patrol_enabled": True,
                    "patrol_interval_seconds": 300,
                    "patrol_jitter_seconds": 0,
                    "patrol_unread_threshold": 3,
                },
                "guard": {"min_reply_interval_seconds": 0},
                "debug": {"debug_mode": True},
            },
            data_dir=tmp_path,
        )
        await plugin.initialize()
        # Pause the periodic loop task wait; we only test threshold trigger here
        called_groups: list[str] = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_run_group_patrol(gid: str, **_kwargs: Any) -> PatrolRunOutcome:
            called_groups.append(gid)
            started.set()
            await release.wait()
            await plugin.cache_store.mark_read(gid)
            return PatrolRunOutcome(gid, "th1", True, "skipped", skipped=True)

        plugin.patrol_runner.run_group_patrol = fake_run_group_patrol  # type: ignore[method-assign]
        try:
            # Messages 1 & 2: below threshold=3 -> no patrol triggered
            for i in range(1, 3):
                ev = _MockEvent(text=f"闲聊-{i}", is_at_or_wake=False)
                await plugin.on_group_message(ev)
                assert ev.is_stopped() is True
            await asyncio.sleep(0.05)
            assert called_groups == []

            # Message 3 hits threshold=3 -> triggers background patrol!
            ev3 = _MockEvent(text="闲聊-3", is_at_or_wake=False)
            await plugin.on_group_message(ev3)
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert called_groups == ["123456789"]

            # Message 4 arrives while patrol is still running -> deduplicated (no 2nd concurrent patrol!)
            ev4 = _MockEvent(text="闲聊-4", is_at_or_wake=False)
            await plugin.on_group_message(ev4)
            assert len(called_groups) == 1

            # Finish patrol and verify next_patrol_at was rescheduled
            release.set()
            pending = plugin.scheduler._threshold_tasks.get("123456789")
            if pending is not None:
                await pending
            rem = plugin.scheduler.get_next_patrol_remaining("123456789")
            assert rem is not None and rem > 250.0
        finally:
            await plugin.terminate()

    asyncio.run(_run())
