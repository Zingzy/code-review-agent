"""The bounded tool-calling investigation loop."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.services.llm_service as llm_mod
from app.agents.tools.workspace_tools import ToolContext
from app.config.settings import LLMConfig
from app.services.sandbox import LocalExecutor
from app.services.llm_service import AIAnalysisResult, LLMService
from app.services.workspace import Workspace


def tool_call_response(name, args, call_id="c1"):
    call = SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
        type="function",
    )
    msg = SimpleNamespace(content=None, tool_calls=[call])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def text_response(text):
    msg = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def make_service():
    service = LLMService.__new__(LLMService)
    service.config = LLMConfig(model="openai/test-model")
    service.client = AsyncMock()
    service.client.chat.completions.create = AsyncMock(
        return_value=AIAnalysisResult(issues=[])
    )
    return service


@pytest.fixture
def ws(tmp_path):
    head = tmp_path / "head"
    base = tmp_path / "base"
    head.mkdir()
    base.mkdir()
    (head / "a.py").write_text("x = 1\n")
    return Workspace(root=str(tmp_path), head_dir=str(head), base_dir=str(base))


@pytest.mark.asyncio
async def test_loop_executes_tools_then_finishes(monkeypatch, ws):
    responses = iter(
        [
            tool_call_response("read_file", {"path": "a.py"}),
            text_response("done investigating"),
        ]
    )
    fake = AsyncMock(side_effect=lambda **kw: next(responses))
    monkeypatch.setattr(llm_mod.litellm, "acompletion", fake)
    service = make_service()

    messages = [{"role": "user", "content": "review this"}]
    transcript = await service._investigate(
        messages,
        "openai/test-model",
        ToolContext(workspace=ws, executor=LocalExecutor()),
        max_rounds=6,
    )

    roles = [m["role"] for m in transcript]
    assert "tool" in roles  # tool result was appended
    tool_msg = next(m for m in transcript if m["role"] == "tool")
    assert "x = 1" in tool_msg["content"]
    assert fake.await_count == 2


@pytest.mark.asyncio
async def test_loop_respects_round_cap(monkeypatch, ws):
    fake = AsyncMock(
        side_effect=lambda **kw: tool_call_response("read_file", {"path": "a.py"})
    )
    monkeypatch.setattr(llm_mod.litellm, "acompletion", fake)
    service = make_service()

    await service._investigate(
        [{"role": "user", "content": "go"}],
        "openai/test-model",
        ToolContext(workspace=ws, executor=LocalExecutor()),
        max_rounds=3,
    )

    assert fake.await_count == 3


@pytest.mark.asyncio
async def test_analyze_code_with_workspace_runs_loop_then_structured(monkeypatch, ws):
    fake = AsyncMock(side_effect=lambda **kw: text_response("no tools needed"))
    monkeypatch.setattr(llm_mod.litellm, "acompletion", fake)
    service = make_service()

    result = await service.analyze_code("a.py", "x = 1", "comprehensive", workspace=ws)

    assert result == []
    assert fake.await_count == 1  # investigation happened
    service.client.chat.completions.create.assert_awaited()  # structured finish
