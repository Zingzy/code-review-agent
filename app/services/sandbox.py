"""
Sandbox execution seam for commands that run over PR checkouts.

Every command executed *over* a checkout (ripgrep today, anything later)
goes through a `SandboxExecutor` so the isolation level is configuration,
not surgery. The executor only ever receives the checkout path and an
argv list — never tokens, never LLM keys, never a shell string.

`LocalExecutor` hardens the in-process path: the child environment is
scrubbed to a minimal allowlist (PATH, HOME, LANG, LC_ALL), timeouts
become results instead of exceptions, and stdout/stderr are capped.
"""

import os
import subprocess
from dataclasses import dataclass

from app.config.settings import SandboxConfig
from app.utils.exceptions import WorkspaceError
from app.utils.logger import logger

# Per-stream output cap; anything beyond it is dropped with a marker.
MAX_STREAM_CHARS = 200_000

_TRUNCATION_MARKER = "\n... (truncated)"

# The ONLY environment variables a child process may inherit.
_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL")


def _cap(text: str) -> str:
    if len(text) > MAX_STREAM_CHARS:
        return text[:MAX_STREAM_CHARS] + _TRUNCATION_MARKER
    return text


@dataclass
class ExecResult:
    """Outcome of one sandboxed command. Streams are capped on construction."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    def __post_init__(self) -> None:
        self.stdout = _cap(self.stdout)
        self.stderr = _cap(self.stderr)


class SandboxExecutor:
    """Protocol: run an argv list inside cwd, bounded by timeout seconds.

    Implementations must accept argv lists ONLY — building a shell string
    anywhere is a bug.
    """

    def run(self, argv: list[str], cwd: str, timeout: int) -> ExecResult:  # pragma: no cover - interface
        raise NotImplementedError


def _scrubbed_env() -> dict[str, str]:
    return {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}


class LocalExecutor(SandboxExecutor):
    """Hardened subprocess runner on the worker host.

    No shell, no env passthrough beyond the allowlist, timeout as data.
    Suitable for trusted repos; flip `[sandbox] provider` for real isolation.
    """

    def run(self, argv: list[str], cwd: str, timeout: int) -> ExecResult:
        if not os.path.isdir(cwd):
            raise WorkspaceError(f"Executor cwd does not exist: {cwd}")
        logger.debug(f"LocalExecutor run: {argv} (cwd={cwd}, timeout={timeout}s)")
        try:
            completed = subprocess.run(
                argv,
                cwd=cwd,
                env=_scrubbed_env(),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            return ExecResult(
                returncode=-1,
                stdout=_decode(e.stdout),
                stderr=_decode(e.stderr) or f"timed out after {timeout}s",
                timed_out=True,
            )
        except (FileNotFoundError, PermissionError, NotADirectoryError) as e:
            return ExecResult(returncode=127, stdout="", stderr=str(e))
        return ExecResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


def _decode(stream: object) -> str:
    if stream is None:
        return ""
    if isinstance(stream, bytes):
        return stream.decode(errors="replace")
    return str(stream)


def get_executor(config: SandboxConfig) -> SandboxExecutor:
    """Build the configured executor. provider="local" is the hardened
    subprocess runner; anything unknown fails closed."""
    if config.provider == "local":
        return LocalExecutor()
    raise WorkspaceError(f"Unknown sandbox provider: {config.provider}")
