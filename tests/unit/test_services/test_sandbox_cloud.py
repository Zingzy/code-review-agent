"""Cloud executor via the cased/sandboxes SDK — fully mocked, no network."""

import shlex
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import app.services.sandbox as sandbox_mod
from app.config.settings import SandboxConfig
from app.services.sandbox import (
    ExecResult,
    LocalExecutor,
    SandboxesExecutor,
    get_executor,
)
from app.services.workspace import Workspace
from app.utils.exceptions import WorkspaceError


class FakeSDKSandbox:
    """Mimics sandboxes.Sandbox (cased-sandboxes 0.7.0)."""

    created: list = []

    def __init__(self, provider):
        self.provider = provider
        self.executed = []
        self.uploads = []
        self.destroyed = False
        self.next_result = SimpleNamespace(
            exit_code=0,
            stdout="a.py:1:x=1\n",
            stderr="",
            duration_ms=1,
            truncated=False,
            timed_out=False,
        )

    @classmethod
    async def create(cls, *, provider=None, **kwargs):
        sandbox = cls(provider)
        cls.created.append({"provider": provider, "kwargs": kwargs, "sandbox": sandbox})
        return sandbox

    async def execute(self, command, env_vars=None, timeout=None):
        self.executed.append(
            {"command": command, "env_vars": env_vars, "timeout": timeout}
        )
        return self.next_result

    async def upload(self, local_path, remote_path):
        self.uploads.append({"local": local_path, "remote": remote_path})
        return True

    async def destroy(self):
        self.destroyed = True
        return True


@pytest.fixture(autouse=True)
def sdk(monkeypatch):
    FakeSDKSandbox.created = []
    monkeypatch.setattr(sandbox_mod, "_SandboxSDK", FakeSDKSandbox)
    monkeypatch.setattr(sandbox_mod, "_sandboxes_executor", None)
    monkeypatch.setattr(sandbox_mod, "_fallback_warned", False)
    monkeypatch.setenv("E2B_API_KEY", "test-e2b-key")
    return FakeSDKSandbox


@pytest.fixture
def checkout(tmp_path):
    (tmp_path / "a.py").write_text("x=1\n")
    return str(tmp_path)


def test_upload_happens_once_per_checkout(sdk, checkout):
    executor = SandboxesExecutor(provider="e2b")

    executor.run(["rg", "-e", "x", "."], cwd=checkout, timeout=17)
    executor.run(["rg", "-e", "y", "."], cwd=checkout, timeout=17)

    assert len(sdk.created) == 1
    assert sdk.created[0]["provider"] == "e2b"
    sandbox = sdk.created[0]["sandbox"]
    assert len(sandbox.uploads) == 1
    # one setup exec (extract) + two commands
    assert len(sandbox.executed) == 3
    assert sandbox.executed[-1]["timeout"] == 17


def test_exec_result_mapping(sdk, checkout):
    executor = SandboxesExecutor(provider="e2b")
    result = executor.run(["rg", "-e", "x", "."], cwd=checkout, timeout=10)

    assert isinstance(result, ExecResult)
    assert result.returncode == 0
    assert "a.py:1:x=1" in result.stdout
    assert result.timed_out is False


def test_exec_result_maps_failure_and_timeout(sdk, checkout):
    executor = SandboxesExecutor(provider="e2b")
    executor.run(["true"], cwd=checkout, timeout=10)  # provision the sandbox
    sandbox = sdk.created[0]["sandbox"]
    sandbox.next_result = SimpleNamespace(
        exit_code=124,
        stdout="",
        stderr="killed",
        duration_ms=1,
        truncated=False,
        timed_out=True,
    )

    result = executor.run(["sleep", "999"], cwd=checkout, timeout=10)

    assert result.returncode == 124
    assert result.stderr == "killed"
    assert result.timed_out is True


def test_argv_metacharacters_are_quoted_into_the_command(sdk, checkout):
    executor = SandboxesExecutor(provider="e2b")
    executor.run(
        ["rg", "-e", "x; rm -rf / && echo $HOME", "."], cwd=checkout, timeout=10
    )

    command = sdk.created[0]["sandbox"].executed[-1]["command"]
    assert shlex.quote("x; rm -rf / && echo $HOME") in command


def test_no_env_passthrough_of_any_kind(sdk, checkout, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    executor = SandboxesExecutor(provider="e2b")
    executor.run(["env"], cwd=checkout, timeout=10)

    create_kwargs = sdk.created[0]["kwargs"]
    assert create_kwargs.get("env_vars") in (None,), "no env may reach the sandbox"
    for call in sdk.created[0]["sandbox"].executed:
        assert call["env_vars"] is None


def test_strict_true_fails_closed_when_sdk_missing(monkeypatch):
    monkeypatch.setattr(sandbox_mod, "_SandboxSDK", None)
    cfg = SandboxConfig(provider="sandboxes", strict=True)

    with pytest.raises(WorkspaceError):
        get_executor(cfg)


def test_strict_true_fails_closed_when_key_missing(monkeypatch):
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    cfg = SandboxConfig(provider="sandboxes", strict=True)

    with pytest.raises(WorkspaceError):
        get_executor(cfg)


def test_fallback_to_local_warns_exactly_once(monkeypatch):
    monkeypatch.setattr(sandbox_mod, "_SandboxSDK", None)
    fake_logger = MagicMock()
    monkeypatch.setattr(sandbox_mod, "logger", fake_logger)
    cfg = SandboxConfig(provider="sandboxes", strict=False)

    first = get_executor(cfg)
    second = get_executor(cfg)

    assert isinstance(first, LocalExecutor)
    assert isinstance(second, LocalExecutor)
    assert fake_logger.warning.call_count == 1


def test_factory_reuses_one_sandboxes_executor(sdk):
    cfg = SandboxConfig(provider="sandboxes")

    first = get_executor(cfg)
    second = get_executor(cfg)

    assert isinstance(first, SandboxesExecutor)
    assert first is second  # sandbox handles (and uploads) are shared per review


def test_release_destroys_cached_sandboxes(sdk, checkout):
    executor = SandboxesExecutor(provider="e2b")
    executor.run(["true"], cwd=checkout, timeout=10)

    executor.release(checkout)

    assert sdk.created[0]["sandbox"].destroyed is True
    # a later run provisions a fresh sandbox instead of using a dead handle
    executor.run(["true"], cwd=checkout, timeout=10)
    assert len(sdk.created) == 2


def test_workspace_cleanup_destroys_the_sandbox(sdk, tmp_path):
    head = tmp_path / "head"
    base = tmp_path / "base"
    head.mkdir()
    base.mkdir()
    (head / "a.py").write_text("x=1\n")
    ws = Workspace(root=str(tmp_path), head_dir=str(head), base_dir=str(base))

    executor = get_executor(SandboxConfig(provider="sandboxes"))
    executor.run(["rg", "-e", "x", "."], cwd=ws.head_dir, timeout=10)

    ws.cleanup()

    assert sdk.created[0]["sandbox"].destroyed is True
