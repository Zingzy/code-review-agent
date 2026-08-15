"""Ephemeral workspace: head+base worktrees from a local fixture repo."""

import subprocess
from pathlib import Path

import pytest

from app.services.workspace import Workspace, WorkspaceManager
from app.utils.exceptions import WorkspaceError


@pytest.fixture
def fixture_repo(tmp_path):
    """A git repo with two commits; returns (url, base_sha, head_sha)."""
    repo = tmp_path / "origin"
    repo.mkdir()

    def git(*args):
        subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            env={
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@t",
                "HOME": str(tmp_path),
                "PATH": "/usr/bin:/bin:/usr/local/bin",
            },
        )

    git("init", "-q", "-b", "main")
    (repo / "a.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / "a.py").write_text("x = 2\ny = 3\n")
    git("add", ".")
    git("commit", "-q", "-m", "head")
    head_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return f"file://{repo}", base_sha, head_sha


def test_creates_head_and_base_worktrees(tmp_path, fixture_repo):
    url, base_sha, head_sha = fixture_repo
    manager = WorkspaceManager(root_dir=str(tmp_path / "ws"))

    ws = manager.create(url, head_sha=head_sha, base_sha=base_sha)
    try:
        assert (Path(ws.head_dir) / "a.py").read_text() == "x = 2\ny = 3\n"
        assert (Path(ws.base_dir) / "a.py").read_text() == "x = 1\n"
    finally:
        ws.cleanup()
    assert not Path(ws.root).exists()


def test_create_failure_raises_workspace_error(tmp_path):
    manager = WorkspaceManager(root_dir=str(tmp_path / "ws"))
    with pytest.raises(WorkspaceError):
        manager.create(
            "file:///nonexistent/repo", head_sha="deadbeef", base_sha="deadbeef"
        )


def test_token_is_never_in_error_messages(tmp_path):
    manager = WorkspaceManager(root_dir=str(tmp_path / "ws"))
    try:
        manager.create(
            "https://github.com/nonexistent-org-zz/nonexistent.git",
            head_sha="deadbeef",
            base_sha="deadbeef",
            token="sekrit-token",
        )
    except WorkspaceError as e:
        assert "sekrit-token" not in str(e)
