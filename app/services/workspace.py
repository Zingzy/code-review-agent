"""
Ephemeral per-review git workspaces.

Creates a disposable checkout with head and base worktrees so analysis
tools (grep, read_file, read_base) operate on a real repository instead
of isolated file contents. Read-only: repository code is never executed.
"""

import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.utils.exceptions import WorkspaceError
from app.utils.logger import logger


@dataclass
class Workspace:
    """Paths of one review's checkout. `root` owns everything."""

    root: str
    head_dir: str
    base_dir: str

    def cleanup(self) -> None:
        # Destroy any cloud sandboxes holding this checkout before the
        # local files go (import here: workspace_tools imports both modules).
        try:
            from app.services.sandbox import release_workspace_sandboxes

            release_workspace_sandboxes(self.root)
        except Exception as e:  # noqa: BLE001 - rmtree must still run
            logger.warning(f"Sandbox release for {self.root} failed: {e}")
        shutil.rmtree(self.root, ignore_errors=True)
        logger.debug(f"Workspace {self.root} removed")


def _redact(text: str, secret: Optional[str]) -> str:
    return text.replace(secret, "***") if secret else text


class WorkspaceManager:
    """Clones PR head+base into an ephemeral directory."""

    def __init__(self, root_dir: str, fetch_depth: int = 50):
        self.root_dir = root_dir
        self.fetch_depth = fetch_depth

    def create(
        self,
        repo_url: str,
        head_sha: str,
        base_sha: str,
        token: Optional[str] = None,
        head_repo_url: Optional[str] = None,
    ) -> Workspace:
        """Build a workspace; raises WorkspaceError on any git failure."""
        root = Path(self.root_dir) / uuid.uuid4().hex
        repo_dir = root / "repo"
        head_dir = root / "head"
        base_dir = root / "base"
        repo_dir.mkdir(parents=True)

        auth_url = self._authed(repo_url, token)
        try:
            self._git(repo_dir, "init", "-q", token=token)
            self._git(repo_dir, "remote", "add", "origin", auth_url, token=token)
            self._fetch(repo_dir, "origin", base_sha, token)
            if head_repo_url and head_repo_url.rstrip("/") != repo_url.rstrip("/"):
                self._git(
                    repo_dir,
                    "remote",
                    "add",
                    "head",
                    self._authed(head_repo_url, token),
                    token=token,
                )
                self._fetch(repo_dir, "head", head_sha, token)
            else:
                self._fetch(repo_dir, "origin", head_sha, token)
            self._git(
                repo_dir, "worktree", "add", "-q", str(head_dir), head_sha, token=token
            )
            self._git(
                repo_dir, "worktree", "add", "-q", str(base_dir), base_sha, token=token
            )
        except WorkspaceError:
            shutil.rmtree(root, ignore_errors=True)
            raise

        logger.info(
            f"Workspace ready at {root} (head {head_sha[:8]}, base {base_sha[:8]})"
        )
        return Workspace(root=str(root), head_dir=str(head_dir), base_dir=str(base_dir))

    @staticmethod
    def _authed(url: str, token: Optional[str]) -> str:
        if token and url.startswith("https://"):
            return url.replace("https://", f"https://x-access-token:{token}@", 1)
        return url

    def _fetch(
        self, repo_dir: Path, remote: str, sha: str, token: Optional[str]
    ) -> None:
        """Fetch a SHA; fall back to fetching all refs for servers that
        don't allow arbitrary-SHA fetches (e.g. local file:// remotes)."""
        try:
            self._git(
                repo_dir,
                "fetch",
                "-q",
                "--depth",
                str(self.fetch_depth),
                remote,
                sha,
                token=token,
            )
        except WorkspaceError:
            self._git(repo_dir, "fetch", "-q", remote, token=token)

    @staticmethod
    def _git(repo_dir: Path, *args: str, token: Optional[str]) -> None:
        result = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            cmd = _redact(" ".join(args), token)
            stderr = _redact(result.stderr.strip(), token)
            raise WorkspaceError(f"git {cmd} failed: {stderr}")
