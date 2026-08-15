"""Workspace tools execute through the sandbox seam, never subprocess directly."""

from dataclasses import dataclass, field

import pytest

from app.agents.tools.workspace_tools import ToolContext, execute_tool, grep
from app.services.sandbox import ExecResult, LocalExecutor
from app.services.workspace import Workspace


@dataclass
class RecordingExecutor:
    """Fake SandboxExecutor that records every call and returns a canned result."""

    result: ExecResult = field(
        default_factory=lambda: ExecResult(
            returncode=0, stdout="a.py:1:match\n", stderr=""
        )
    )
    calls: list = field(default_factory=list)

    def run(self, argv: list[str], cwd: str, timeout: int) -> ExecResult:
        self.calls.append({"argv": argv, "cwd": cwd, "timeout": timeout})
        return self.result


@pytest.fixture
def ws(tmp_path):
    head = tmp_path / "head"
    base = tmp_path / "base"
    head.mkdir()
    base.mkdir()
    (head / "app.py").write_text("def handler():\n    return 42\n")
    (base / "app.py").write_text("def handler():\n    return 41\n")
    return Workspace(root=str(tmp_path), head_dir=str(head), base_dir=str(base))


def make_ctx(ws, executor, timeout=17):
    return ToolContext(workspace=ws, executor=executor, command_timeout=timeout)


def test_grep_runs_through_the_executor(ws):
    fake = RecordingExecutor()
    ctx = make_ctx(ws, fake)

    out = grep(ctx, "handler")

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["argv"][0] == "rg"
    assert call["argv"][-2:] == ["handler", "."]
    assert call["cwd"] == ws.head_dir
    assert call["timeout"] == 17
    assert "a.py:1:match" in out


def test_grep_argv_includes_glob_and_max_results(ws):
    fake = RecordingExecutor()
    ctx = make_ctx(ws, fake)

    grep(ctx, "handler", glob="*.py", max_results=5)

    argv = fake.calls[0]["argv"]
    assert "-g" in argv and "*.py" in argv
    assert "-m" in argv and "5" in argv
    # argv list only — the pattern is one element, never a shell string
    assert "handler" in argv


def test_grep_maps_returncode_one_to_no_matches(ws):
    fake = RecordingExecutor(result=ExecResult(returncode=1, stdout="", stderr=""))

    assert "no matches" in grep(make_ctx(ws, fake), "zzz").lower()


def test_grep_reports_errors_from_stderr(ws):
    fake = RecordingExecutor(
        result=ExecResult(returncode=2, stdout="", stderr="regex parse error")
    )

    out = grep(make_ctx(ws, fake), "(")
    assert "grep error" in out.lower()
    assert "regex parse error" in out


def test_grep_reports_timeout_as_text(ws):
    fake = RecordingExecutor(
        result=ExecResult(returncode=-1, stdout="", stderr="", timed_out=True)
    )

    out = grep(make_ctx(ws, fake), "handler")
    assert "timed out" in out.lower()


def test_grep_behavior_identical_through_real_local_executor(ws):
    ctx = ToolContext(workspace=ws, executor=LocalExecutor())

    out = grep(ctx, "handler")
    assert "app.py" in out and ":1:" in out

    assert "no matches" in grep(ctx, "zzz_not_there").lower()


@pytest.mark.asyncio
async def test_execute_tool_dispatches_grep_through_executor(ws):
    fake = RecordingExecutor()
    ctx = make_ctx(ws, fake)

    out = await execute_tool(ctx, "grep", {"pattern": "handler"})

    assert len(fake.calls) == 1
    assert "a.py:1:match" in out


@pytest.mark.asyncio
async def test_reads_never_touch_the_executor(ws):
    """read_file/read_base are direct filesystem reads — nothing to execute."""
    fake = RecordingExecutor()
    ctx = make_ctx(ws, fake)

    head = await execute_tool(ctx, "read_file", {"path": "app.py"})
    base = await execute_tool(ctx, "read_base", {"path": "app.py"})

    assert "return 42" in head and "return 41" in base
    assert fake.calls == []


def test_workspace_tools_module_no_longer_calls_subprocess():
    import inspect

    import app.agents.tools.workspace_tools as mod

    assert "subprocess" not in inspect.getsource(mod)
