"""Pytest fixtures: stub minimal astrbot APIs if absent, and mount plugin root as a package."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from typing import Any


def _install_astrbot_stubs() -> None:
    if "astrbot.api" in sys.modules:
        return

    astrbot_pkg = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    provider_mod = types.ModuleType("astrbot.api.provider")
    star_mod = types.ModuleType("astrbot.api.star")
    core_mod = types.ModuleType("astrbot.core")
    message_mod = types.ModuleType("astrbot.core.message")
    platform_mod = types.ModuleType("astrbot.core.platform")
    msg_type_mod = types.ModuleType("astrbot.core.platform.message_type")

    class _NoopLogger:
        def debug(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def info(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def warning(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def error(self, *_args: Any, **_kwargs: Any) -> None:
            pass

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

    class _DummyStar:
        def __init__(self, context: Any) -> None:
            self.context = context

    class _DummyStarTools:
        @classmethod
        def get_data_dir(cls, plugin_name: str | None = None) -> Path:
            return Path.cwd() / ".local_plugin_data" / (plugin_name or "astrbot_plugin_better_response")

    class _DummyMessageType:
        GROUP_MESSAGE = "GroupMessage"

    api_mod.AstrBotConfig = dict  # type: ignore[attr-defined]
    api_mod.logger = _NoopLogger()  # type: ignore[attr-defined]
    event_mod.AstrMessageEvent = Any  # type: ignore[attr-defined]
    event_mod.filter = _DummyFilter()  # type: ignore[attr-defined]
    provider_mod.LLMResponse = Any  # type: ignore[attr-defined]
    provider_mod.ProviderRequest = Any  # type: ignore[attr-defined]
    star_mod.Context = Any  # type: ignore[attr-defined]
    star_mod.Star = _DummyStar  # type: ignore[attr-defined]
    star_mod.StarTools = _DummyStarTools  # type: ignore[attr-defined]
    message_mod.components = None  # type: ignore[attr-defined]
    msg_type_mod.MessageType = _DummyMessageType  # type: ignore[attr-defined]

    astrbot_pkg.api = api_mod  # type: ignore[attr-defined]
    astrbot_pkg.core = core_mod  # type: ignore[attr-defined]
    core_mod.message = message_mod  # type: ignore[attr-defined]
    core_mod.platform = platform_mod  # type: ignore[attr-defined]
    platform_mod.message_type = msg_type_mod  # type: ignore[attr-defined]

    sys.modules.update(
        {
            "astrbot": astrbot_pkg,
            "astrbot.api": api_mod,
            "astrbot.api.event": event_mod,
            "astrbot.api.provider": provider_mod,
            "astrbot.api.star": star_mod,
            "astrbot.core": core_mod,
            "astrbot.core.message": message_mod,
            "astrbot.core.platform": platform_mod,
            "astrbot.core.platform.message_type": msg_type_mod,
        }
    )


_install_astrbot_stubs()

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PKG_NAME = "astrbot_better_response"

if _PKG_NAME not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        _PKG_NAME,
        _REPO_ROOT / "__init__.py",
        submodule_search_locations=[str(_REPO_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_PKG_NAME] = module
    spec.loader.exec_module(module)
