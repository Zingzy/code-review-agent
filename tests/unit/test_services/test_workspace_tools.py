"""Read-only investigation tools over a workspace."""

import pytest

from app.agents.tools.workspace_tools import (
    TOOL_DEFINITIONS,
    ToolContext,
    execute_tool,
    grep,
    read_file,
)
from app.services.sandbox import LocalExecutor
from app.services.workspace import Workspace


@pytest.fixture
def ws(tmp_path):
    head = tmp_path / "head"
    base = tmp_path / "base"
    head.mkdir()
    base.mkdir()
    (head / "app.py").write_text("def handler():\n    return 42\n")
    (head / "util.py").write_text("VALUE = 'handler-target'\n")
    (base / "app.py").write_text("def handler():\n    return 41\n")
    return Workspace(root=str(tmp_path), head_dir=str(head), base_dir=str(base))


@pytest.fixture
def ctx(ws):
    return ToolContext(workspace=ws, executor=LocalExecutor())


def test_grep_finds_matches_with_lines(ctx):
    out = grep(ctx, "handler")
    assert "app.py" in out and "util.py" in out
    assert ":1:" in out  # file:line format


def test_grep_no_matches_says_so(ctx):
    assert "no matches" in grep(ctx, "zzz_not_there").lower()


def test_read_file_numbers_lines_and_slices(ctx):
    out = read_file(ctx, "app.py", start_line=2, end_line=2)
    assert "2" in out and "return 42" in out and "def handler" not in out


@pytest.mark.asyncio
async def test_read_base_reads_old_version(ctx):
    out = await execute_tool(ctx, "read_base", {"path": "app.py"})
    assert "return 41" in out


def test_path_escape_is_blocked(ctx):
    out = read_file(ctx, "../../../etc/passwd")
    assert "invalid path" in out.lower()


@pytest.mark.asyncio
async def test_execute_tool_unknown_name(ctx):
    assert "unknown tool" in (await execute_tool(ctx, "rm_rf", {})).lower()


@pytest.mark.asyncio
async def test_execute_tool_bad_arguments_reported_as_text(ctx):
    out = await execute_tool(ctx, "read_file", {"nope": "x"})
    assert "bad arguments" in out.lower()


def test_tool_definitions_are_openai_format():
    names = {t["function"]["name"] for t in TOOL_DEFINITIONS}
    assert names == {"grep", "read_file", "read_base", "kb_search"}
