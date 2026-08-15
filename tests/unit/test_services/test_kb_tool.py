"""kb_search pull tool: searches the KB when available, degrades otherwise."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

import app.agents.tools.workspace_tools as tools_mod
from app.agents.tools.workspace_tools import (
    TOOL_DEFINITIONS,
    ToolContext,
    execute_tool,
)
from app.services.sandbox import LocalExecutor
from app.services.workspace import Workspace

HITS = [
    {
        "kind": "note",
        "path": "AGENTS.md",
        "symbol_or_claim": "Use loguru for all logging.",
        "snippet": "Use loguru for all logging.",
        "source": "AGENTS.md",
        "score": 0.03,
    },
    {
        "kind": "chunk",
        "path": "app/x.py",
        "symbol_or_claim": "greet",
        "snippet": "def greet(name): ...",
        "source": "app/x.py:1-3",
        "score": 0.02,
    },
]


@pytest.fixture
def ws(tmp_path):
    head = tmp_path / "head"
    base = tmp_path / "base"
    head.mkdir()
    base.mkdir()
    return Workspace(root=str(tmp_path), head_dir=str(head), base_dir=str(base))


def kb_context(ws, session=None):
    session = session or MagicMock()

    @asynccontextmanager
    async def factory():
        yield session

    return ToolContext(
        workspace=ws,
        executor=LocalExecutor(),
        kb_repo_id=uuid4(),
        session_factory=factory,
    )


def test_kb_search_is_advertised_to_the_model():
    names = {t["function"]["name"] for t in TOOL_DEFINITIONS}
    assert "kb_search" in names


@pytest.mark.asyncio
async def test_kb_search_without_kb_says_unavailable(ws):
    ctx = ToolContext(workspace=ws, executor=LocalExecutor())

    out = await execute_tool(ctx, "kb_search", {"query": "logging"})

    assert out == "Knowledge base unavailable."


@pytest.mark.asyncio
async def test_kb_search_without_repo_id_says_unavailable(ws):
    ctx = kb_context(ws)
    ctx.kb_repo_id = None

    out = await execute_tool(ctx, "kb_search", {"query": "logging"})

    assert out == "Knowledge base unavailable."


@pytest.mark.asyncio
async def test_kb_search_renders_hits_as_source_snippet_lines(monkeypatch, ws):
    fake_search = AsyncMock(return_value=HITS)
    monkeypatch.setattr(tools_mod, "kb_search", fake_search)
    ctx = kb_context(ws)

    out = await execute_tool(ctx, "kb_search", {"query": "logging"})

    assert "AGENTS.md: Use loguru for all logging." in out
    assert "app/x.py:1-3: def greet(name): ..." in out
    args = fake_search.await_args.args
    assert args[1] == ctx.kb_repo_id
    assert args[2] == "logging"


@pytest.mark.asyncio
async def test_kb_search_no_hits_says_so(monkeypatch, ws):
    monkeypatch.setattr(tools_mod, "kb_search", AsyncMock(return_value=[]))
    ctx = kb_context(ws)

    out = await execute_tool(ctx, "kb_search", {"query": "zzz"})

    assert "no knowledge base results" in out.lower()


@pytest.mark.asyncio
async def test_kb_search_failure_degrades_to_text(monkeypatch, ws):
    monkeypatch.setattr(
        tools_mod, "kb_search", AsyncMock(side_effect=RuntimeError("db down"))
    )
    ctx = kb_context(ws)

    out = await execute_tool(ctx, "kb_search", {"query": "logging"})

    assert "failed" in out.lower()
    assert "db down" in out
