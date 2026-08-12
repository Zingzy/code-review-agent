"""Hardened local executor: env scrubbing, timeouts, caps, argv-only."""

import os
import shutil
import sys

import pytest

from app.config.settings import SandboxConfig
from app.services.sandbox import (
    MAX_STREAM_CHARS,
    ExecResult,
    LocalExecutor,
    get_executor,
)
from app.utils.exceptions import WorkspaceError

ENV_BIN = shutil.which("env") or "/usr/bin/env"


@pytest.fixture
def executor():
    return LocalExecutor()


def test_env_is_scrubbed_to_allowlist(executor, tmp_path, monkeypatch):
    """The load-bearing test: a secret in the worker env must never reach
    a child process, while PATH survives so tools still resolve."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-do-not-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret-do-not-leak")
    monkeypatch.setenv("DATABASE_URL", "postgres://user:hunter2@db/prod")

    result = executor.run([ENV_BIN], cwd=str(tmp_path), timeout=10)

    assert result.returncode == 0
    assert "sk-ant-secret-do-not-leak" not in result.stdout
    assert "sk-openai-secret-do-not-leak" not in result.stdout
    assert "hunter2" not in result.stdout
    assert "ANTHROPIC_API_KEY" not in result.stdout
    assert "PATH=" in result.stdout


def test_allowlist_vars_pass_through(executor, tmp_path, monkeypatch):
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    result = executor.run([ENV_BIN], cwd=str(tmp_path), timeout=10)
    assert "LANG=en_US.UTF-8" in result.stdout


def test_success_returns_exec_result(executor, tmp_path):
    result = executor.run(
        [sys.executable, "-c", "print('ok')"], cwd=str(tmp_path), timeout=10
    )
    assert isinstance(result, ExecResult)
    assert result.returncode == 0
    assert result.stdout.strip() == "ok"
    assert result.timed_out is False


def test_timeout_yields_result_not_exception(executor, tmp_path):
    result = executor.run(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=str(tmp_path),
        timeout=1,
    )
    assert result.timed_out is True
    assert result.returncode != 0


def test_stdout_capped_with_marker(executor, tmp_path):
    result = executor.run(
        [sys.executable, "-c", f"print('x' * {MAX_STREAM_CHARS + 5000})"],
        cwd=str(tmp_path),
        timeout=30,
    )
    assert len(result.stdout) <= MAX_STREAM_CHARS + 100
    assert "truncated" in result.stdout


def test_stderr_capped_with_marker():
    result = ExecResult(
        returncode=1, stdout="", stderr="e" * (MAX_STREAM_CHARS + 5000)
    )
    assert len(result.stderr) <= MAX_STREAM_CHARS + 100
    assert "truncated" in result.stderr


def test_shell_metacharacters_stay_literal(executor, tmp_path, monkeypatch):
    """argv lists only — metacharacters and env refs must not be interpreted."""
    monkeypatch.setenv("LEAKME", "leaked-value")
    result = executor.run(
        [ENV_BIN, "echo", "hi; touch pwned && echo $LEAKME"],
        cwd=str(tmp_path),
        timeout=10,
    )
    assert result.returncode == 0
    assert "hi; touch pwned && echo $LEAKME" in result.stdout
    assert "leaked-value" not in result.stdout
    assert not (tmp_path / "pwned").exists()


def test_missing_cwd_raises_workspace_error(executor, tmp_path):
    with pytest.raises(WorkspaceError):
        executor.run([ENV_BIN], cwd=str(tmp_path / "nope"), timeout=10)


def test_missing_binary_is_a_result_not_a_crash(executor, tmp_path):
    result = executor.run(
        ["definitely-not-a-real-binary-xyz"], cwd=str(tmp_path), timeout=10
    )
    assert result.returncode != 0
    assert "definitely-not-a-real-binary-xyz" in result.stderr


class TestSandboxConfig:
    def test_defaults(self):
        cfg = SandboxConfig()
        assert cfg.provider == "local"
        assert cfg.sandboxes_provider == "e2b"
        assert cfg.strict is False
        assert cfg.command_timeout == 30

    def test_settings_wires_sandbox_section(self):
        from app.config.settings import Settings

        assert "sandbox" in Settings.model_fields

    def test_config_toml_has_sandbox_section(self):
        import toml

        data = toml.load(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "config.toml")
        )
        assert data.get("sandbox", {}).get("provider") == "local"


class TestFactory:
    def test_local_provider_returns_local_executor(self):
        executor = get_executor(SandboxConfig(provider="local"))
        assert isinstance(executor, LocalExecutor)
