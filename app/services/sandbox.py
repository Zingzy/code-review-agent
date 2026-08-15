"""
Sandbox execution seam for commands that run over PR checkouts.

Every command executed *over* a checkout (ripgrep today, anything later)
goes through a `SandboxExecutor` so the isolation level is configuration,
not surgery. The executor only ever receives the checkout path and an
argv list — never tokens, never LLM keys, never a shell string.

`LocalExecutor` hardens the in-process path: the child environment is
scrubbed to a minimal allowlist (PATH, HOME, LANG, LC_ALL), timeouts
become results instead of exceptions, and stdout/stderr are capped.

`SandboxesExecutor` runs the same argv contract inside a cloud microVM
via the cased/sandboxes SDK. Facts verified against the actual repo
(github.com/cased/sandboxes) and the installed package (v0.7.0):

- PyPI package `cased-sandboxes`, import name `sandboxes`.
- High-level API is async-only: `sandbox = await Sandbox.create(*,
  provider=None, fallback=None, labels=None, env_vars=None, timeout=300,
  image=None, **kwargs)`; `await sandbox.execute(command: str,
  env_vars=None, timeout=None) -> ExecutionResult`; `await
  sandbox.upload(local_path, remote_path) -> bool` (single files, hence
  the tarball dance below); `await sandbox.destroy() -> bool`.
- `ExecutionResult` fields: exit_code, stdout, stderr, duration_ms,
  truncated, timed_out.
- Providers: e2b (default here), modal, daytona, hopx, vercel, sprites,
  cloudflare — each authenticates via its own env var (E2B_API_KEY,
  MODAL_TOKEN_ID/MODAL_TOKEN_SECRET, DAYTONA_API_KEY, ...).

Activation path: set `[sandbox] provider = "sandboxes"` (and
`sandboxes_provider`) in config.toml, put the backend's key (e.g.
E2B_API_KEY) in the worker's .env, and set `strict = true` for the
fail-closed multi-tenant posture. The sandbox itself never receives any
environment passthrough — `env_vars` is never populated.
"""

import asyncio
import concurrent.futures
import hashlib
import os
import shlex
import subprocess
import tarfile
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Optional

from app.config.settings import SandboxConfig
from app.utils.exceptions import WorkspaceError
from app.utils.logger import logger

try:  # the unavailability path is real config, not an import failure
    from sandboxes import Sandbox as _SandboxSDK
except Exception:  # pragma: no cover - exercised via monkeypatch in tests
    _SandboxSDK = None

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

    def run(
        self, argv: list[str], cwd: str, timeout: int
    ) -> ExecResult:  # pragma: no cover - interface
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


# Credentials each sandboxes backend needs before it can possibly work.
_PROVIDER_KEYS = {
    "e2b": ("E2B_API_KEY",),
    "modal": ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"),
    "daytona": ("DAYTONA_API_KEY",),
    "hopx": ("HOPX_API_KEY",),
    "vercel": ("VERCEL_TOKEN",),
    "sprites": ("SPRITES_TOKEN",),
}

# How long past the command timeout we wait for the SDK round-trip
# (sandbox provisioning, upload) before giving up.
_SDK_GRACE_SECONDS = 120


class SandboxesExecutor(SandboxExecutor):
    """Cloud microVM executor backed by the cased/sandboxes SDK.

    One sandbox per checkout directory: the first command tars and
    uploads the checkout, later commands reuse the cached handle. The
    sandbox receives the checkout and argv — nothing else, ever.
    """

    def __init__(self, provider: str = "e2b"):
        if _SandboxSDK is None:
            raise WorkspaceError("cased-sandboxes SDK is not installed")
        missing = [k for k in _PROVIDER_KEYS.get(provider, ()) if not os.environ.get(k)]
        if missing:
            raise WorkspaceError(
                f"sandboxes provider '{provider}' is missing credentials: "
                + ", ".join(missing)
            )
        self._provider = provider
        # checkout realpath -> (sdk sandbox handle, remote checkout dir)
        self._handles: dict[str, tuple[Any, str]] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()

    # -- sync seam over the async-only SDK ---------------------------------
    def _submit(self, coro: Any, timeout: float) -> Any:
        """Run a coroutine on this executor's private event-loop thread so
        SDK objects always live on one loop, callers stay synchronous."""
        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                thread = threading.Thread(
                    target=self._loop.run_forever, name="sandboxes-sdk", daemon=True
                )
                thread.start()
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def run(self, argv: list[str], cwd: str, timeout: int) -> ExecResult:
        if not os.path.isdir(cwd):
            raise WorkspaceError(f"Executor cwd does not exist: {cwd}")
        logger.debug(f"SandboxesExecutor run: {argv} (cwd={cwd}, timeout={timeout}s)")
        try:
            return self._submit(
                self._run(argv, cwd, timeout), timeout=timeout + _SDK_GRACE_SECONDS
            )
        except concurrent.futures.TimeoutError:
            return ExecResult(
                returncode=-1,
                stdout="",
                stderr=f"sandbox command timed out after {timeout}s",
                timed_out=True,
            )

    async def _run(self, argv: list[str], cwd: str, timeout: int) -> ExecResult:
        sandbox, remote_dir = await self._sandbox_for(cwd)
        # The SDK takes one command string; shlex-quoting every element
        # preserves the seam's argv semantics inside the sandbox shell.
        command = f"cd {shlex.quote(remote_dir)} && {shlex.join(argv)}"
        result = await sandbox.execute(command, timeout=timeout)
        return ExecResult(
            returncode=result.exit_code,
            stdout=result.stdout or "",
            stderr=result.stderr or "",
            timed_out=bool(getattr(result, "timed_out", False)),
        )

    async def _sandbox_for(self, cwd: str) -> tuple[Any, str]:
        """Provision (once) and cache a sandbox holding this checkout."""
        key = os.path.realpath(cwd)
        cached = self._handles.get(key)
        if cached is not None:
            return cached

        sandbox = await _SandboxSDK.create(provider=self._provider)
        remote_dir = f"/workspace/{hashlib.sha1(key.encode()).hexdigest()[:12]}"
        archive = tempfile.NamedTemporaryFile(suffix=".tgz", delete=False)
        try:
            archive.close()
            with tarfile.open(archive.name, "w:gz") as tar:
                tar.add(key, arcname=".")
            await sandbox.upload(archive.name, f"{remote_dir}.tgz")
            extract = (
                f"mkdir -p {shlex.quote(remote_dir)} && "
                f"tar xzf {shlex.quote(remote_dir + '.tgz')} -C {shlex.quote(remote_dir)}"
            )
            result = await sandbox.execute(extract, timeout=_SDK_GRACE_SECONDS)
            if result.exit_code != 0:
                raise WorkspaceError(
                    f"checkout upload to sandbox failed: {result.stderr[:500]}"
                )
        except Exception:
            try:
                await sandbox.destroy()
            except Exception as destroy_error:  # noqa: BLE001 - best effort
                logger.warning(f"Orphaned sandbox cleanup failed: {destroy_error}")
            raise
        finally:
            os.unlink(archive.name)

        logger.info(f"Sandbox provisioned for {key} ({self._provider})")
        self._handles[key] = (sandbox, remote_dir)
        return sandbox, remote_dir

    def release(self, root: str) -> None:
        """Destroy every cached sandbox whose checkout lives under root."""
        root_key = os.path.realpath(root)
        stale = [
            key
            for key in self._handles
            if key == root_key or key.startswith(root_key + os.sep)
        ]
        for key in stale:
            sandbox, _ = self._handles.pop(key)
            try:
                self._submit(sandbox.destroy(), timeout=_SDK_GRACE_SECONDS)
                logger.debug(f"Sandbox for {key} destroyed")
            except Exception as e:  # noqa: BLE001 - cleanup must not raise
                logger.warning(f"Failed to destroy sandbox for {key}: {e}")


# One shared cloud executor per worker process so every ToolContext in a
# review reuses the same sandbox handles (upload once per checkout).
_sandboxes_executor: Optional[SandboxesExecutor] = None

# strict=False fallback is announced once per process, not per command.
_fallback_warned = False


def release_workspace_sandboxes(root: str) -> None:
    """Destroy any cloud sandboxes provisioned for a workspace checkout.

    Called from Workspace.cleanup(); a no-op on the local provider.
    """
    if _sandboxes_executor is not None:
        _sandboxes_executor.release(root)


def get_executor(config: SandboxConfig) -> SandboxExecutor:
    """Build the configured executor.

    provider="local" is the hardened subprocess runner. For
    provider="sandboxes", init failure (missing SDK or credentials)
    raises WorkspaceError when strict=True — the fail-closed multi-tenant
    posture — and otherwise warns once and falls back to LocalExecutor.
    """
    global _sandboxes_executor, _fallback_warned
    if config.provider == "local":
        return LocalExecutor()
    if config.provider == "sandboxes":
        if (
            _sandboxes_executor is not None
            and _sandboxes_executor._provider == config.sandboxes_provider
        ):
            return _sandboxes_executor
        try:
            executor = SandboxesExecutor(provider=config.sandboxes_provider)
        except WorkspaceError as e:
            if config.strict:
                raise WorkspaceError(
                    f"cloud sandbox unavailable and [sandbox] strict=true: {e}"
                ) from e
            if not _fallback_warned:
                _fallback_warned = True
                logger.warning(
                    f"Cloud sandbox unavailable ({e}); falling back to the "
                    "hardened LocalExecutor. Set [sandbox] strict=true to fail closed."
                )
            return LocalExecutor()
        _sandboxes_executor = executor
        return executor
    raise WorkspaceError(f"Unknown sandbox provider: {config.provider}")
