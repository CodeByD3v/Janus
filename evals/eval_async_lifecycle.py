"""Async lifecycle regressions for MCP/toolset teardown."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from google.adk.events import Event
from google.adk.runners import InMemoryRunner
from google.genai.types import Content, FunctionCall, Part

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import core.orchestrator as orchestrator
from core.agents import _build_reviewer_toolset, close_agent_toolsets
from core.config import settings as real_settings
from core.orchestrator import _ask


class _Agent:
    def __init__(self, *tools):
        self.tools = list(tools)


class _SlowSyncTool:
    def __init__(self, delay: float):
        self.delay = delay
        self.called = False

    def close(self):
        self.called = True
        import time

        time.sleep(self.delay)


class _NeverRunner:
    def run_async(self, **kwargs):
        async def events():
            await asyncio.Event().wait()
            yield None

        return events()


class _CircuitBreaker:
    def allow_request(self):
        return True

    def record_failure(self):
        pass


class _SlowAsyncTool:
    def __init__(self, started: asyncio.Event):
        self.started = started

    async def close(self):
        self.started.set()
        await asyncio.Event().wait()



def test_sync_tool_close_is_offloaded_and_bounded():
    async def scenario():
        tool = _SlowSyncTool(0.15)
        heartbeat = False

        close_task = asyncio.create_task(
            close_agent_toolsets(_Agent(tool), timeout=0.02)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0.005)
        heartbeat = True
        await close_task
        return heartbeat, tool.called

    heartbeat, called = asyncio.run(scenario())
    assert heartbeat is True
    assert called is True


def test_llm_stream_is_bounded_by_call_timeout(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        orchestrator,
        "settings",
        replace(real_settings, LLM_CALL_TIMEOUT_SECONDS=0.02),  # type: ignore
    )
    monkeypatch.setattr(orchestrator, "_circuit_breaker", _CircuitBreaker())

    async def scenario():
        with pytest.raises(RuntimeError, match="failed after 1 attempts"):
            await _ask(
                _NeverRunner(),
                "session",
                "user",
                "request",
                max_retries=1,
            )

    asyncio.run(scenario())


def test_async_tool_close_is_bounded():
    async def scenario():
        started = asyncio.Event()
        await close_agent_toolsets(_Agent(_SlowAsyncTool(started)), timeout=0.02)
        return started.is_set()

    assert asyncio.run(scenario()) is True


def test_stdio_toolset_keeps_cleanup_on_its_owner_after_a_failed_turn(capfd):
    async def scenario():
        toolset = _build_reviewer_toolset()

        async def failing_turn():
            tools = await toolset.get_tools()
            names = {tool.name for tool in tools}
            assert "write_candidate_test" in names
            assert "run_full_gate" not in names
            raise RuntimeError("model request failed")

        try:
            with pytest.raises(RuntimeError, match="model request failed"):
                await asyncio.wait_for(failing_turn(), timeout=30)
        finally:
            await close_agent_toolsets(_Agent(toolset))

        # The separate close caller should neither be canceled nor leave the
        # cached session behind when the toolset is used again.
        tools = await asyncio.wait_for(toolset.get_tools(), timeout=30)
        assert tools
        await close_agent_toolsets(_Agent(toolset))

    asyncio.run(scenario())
    assert "Error during MCP" not in capfd.readouterr().err

def test_llm_turn_returns_only_final_visible_model_text(monkeypatch: pytest.MonkeyPatch):
    def event(*parts, role="model", partial=False):
        return Event(author="reviewer", content=Content(role=role, parts=list(parts)), partial=partial)

    class Runner:
        async def run_async(self, **kwargs):
            yield event(Part(text="Preparing a tool call"), Part(function_call=FunctionCall(name="check")))
            yield event(Part(text="Partial answer"), partial=True)
            yield event(Part(text="Earlier response"))
            yield event(Part(text="Internal model reasoning", thought=True), Part(text="PASS"), Part(text=" confirmed"))
            yield event(Part(text="Internal trailing thought", thought=True))
            yield event(Part(text="User content"), role="user")

    class Breaker(_CircuitBreaker):
        def record_success(self):
            pass

    monkeypatch.setattr(orchestrator, "_circuit_breaker", Breaker())
    text, *_ = asyncio.run(_ask(cast(InMemoryRunner, Runner()), "session", "user", "request", max_retries=1))
    assert text == "PASS confirmed"
