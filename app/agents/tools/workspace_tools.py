"""
Read-only investigation tools the reviewer can call over a workspace.

All tools return plain strings (the model consumes them verbatim) and are
hard-capped in size. Nothing here executes repository code.

Boundary rule: anything that *executes* a command over the checkout goes
through `ctx.executor` (the sandbox seam); plain filesystem reads
(read_file/read_base) stay direct.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from uuid import UUID

from app.config.settings import get_settings
from app.services.kb.search import kb_search
from app.services.sandbox import SandboxExecutor, get_executor
from app.services.workspace import Workspace
from app.utils.exceptions import WorkspaceError
from app.utils.logger import logger

MAX_OUTPUT_CHARS = 8000

# How many KB hits one kb_search tool call returns to the model.
KB_SEARCH_K = 8


@dataclass
class ToolContext:
    """Everything a tool call may need: the checkout plus optional KB access.

    `executor` is the sandbox seam: every command that runs over the
    checkout goes through it (build one via
    `app.services.sandbox.get_executor`). `command_timeout` caps each
    executed command in seconds.

    `session_factory` is an async-context-manager factory (e.g.
    `DatabaseManager.get_session`); when it or `kb_repo_id` is missing the
    kb_search tool degrades to "Knowledge base unavailable."
    """

    workspace: Workspace
    executor: SandboxExecutor
    command_timeout: int = 30
    kb_repo_id: Optional[UUID] = None
    session_factory: Optional[Callable[[], Any]] = None


def build_tool_context(workspace: Workspace, **kwargs: Any) -> ToolContext:
    """ToolContext with the configured sandbox executor — the one
    construction point every investigation loop should use."""
    cfg = get_settings().sandbox
    return ToolContext(
        workspace=workspace,
        executor=get_executor(cfg),
        command_timeout=cfg.command_timeout,
        **kwargs,
    )


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": (
                "Search the repository (the PR's head checkout) with ripgrep. "
                "Use to find definitions, callers, usages, or similar code "
                "before flagging an issue."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex pattern"},
                    "glob": {
                        "type": "string",
                        "description": "Optional file glob, e.g. '*.py'",
                    },
                    "max_results": {"type": "integer", "default": 30},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file (or line range) from the PR's head checkout, with line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_base",
            "description": "Read a file (or line range) as it was BEFORE this PR (base worktree). Use to compare old vs new behavior.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "kb_search",
            "description": (
                "Search the repository's knowledge base: conventions, past "
                "design notes, code chunks. Use before claiming 'this repo "
                "never/always does X'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search terms (names, conventions, concepts)",
                    },
                },
                "required": ["query"],
            },
        },
    },
]


def _resolve(root_dir: str, rel_path: str) -> Path | None:
    candidate = (Path(root_dir) / rel_path).resolve()
    return candidate if candidate.is_relative_to(Path(root_dir).resolve()) else None


def _cap(text: str) -> str:
    if len(text) > MAX_OUTPUT_CHARS:
        return text[:MAX_OUTPUT_CHARS] + "\n... (truncated)"
    return text


def grep(
    ctx: ToolContext, pattern: str, glob: str | None = None, max_results: int = 30
) -> str:
    cmd = ["rg", "-n", "--no-heading", "--color", "never", "-m", str(max_results)]
    if glob:
        cmd += ["-g", glob]
    cmd += ["-e", pattern, "."]
    try:
        result = ctx.executor.run(
            cmd, cwd=ctx.workspace.head_dir, timeout=ctx.command_timeout
        )
    except WorkspaceError as e:
        return f"grep unavailable: {e}"
    if result.timed_out:
        return f"grep timed out after {ctx.command_timeout}s."
    if result.returncode == 1:
        return "No matches found."
    if result.returncode != 0:
        return f"grep error: {result.stderr.strip()[:500]}"
    return _cap(result.stdout)


def _read(
    root_dir: str, path: str, start_line: int | None, end_line: int | None
) -> str:
    resolved = _resolve(root_dir, path)
    if resolved is None:
        return "Invalid path: escapes the repository."
    if not resolved.is_file():
        return f"File not found: {path}"
    lines = resolved.read_text(errors="replace").splitlines()
    start = max(1, start_line or 1)
    end = min(len(lines), end_line or len(lines))
    numbered = [f"{i}\t{lines[i - 1]}" for i in range(start, end + 1)]
    return _cap("\n".join(numbered) or "(empty range)")


def read_file(
    ctx: ToolContext,
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    return _read(ctx.workspace.head_dir, path, start_line, end_line)


def read_base(
    ctx: ToolContext,
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    return _read(ctx.workspace.base_dir, path, start_line, end_line)


async def _kb_search(ctx: ToolContext, query: str) -> str:
    """Pull-mode KB search; degrades to a plain message without a KB."""
    if ctx.session_factory is None or ctx.kb_repo_id is None:
        return "Knowledge base unavailable."
    async with ctx.session_factory() as session:
        hits = await kb_search(session, ctx.kb_repo_id, query, k=KB_SEARCH_K)
    if not hits:
        return "No knowledge base results."
    lines = "\n".join(
        f"- {hit.get('source', '')}: {hit.get('snippet', '')}" for hit in hits
    )
    return _cap(lines)


# Sync handlers take the ToolContext; kb_search is dispatched separately
# because it is async.
_HANDLERS = {"grep": grep, "read_file": read_file, "read_base": read_base}


async def execute_tool(ctx: ToolContext, name: str, arguments: Dict[str, Any]) -> str:
    """Dispatch one model tool call; never raises — errors go back as text."""
    try:
        if name == "kb_search":
            result = await _kb_search(ctx, **arguments)
        else:
            handler = _HANDLERS.get(name)
            if handler is None:
                return f"Unknown tool: {name}"
            result = handler(ctx, **arguments)
    except TypeError as e:
        return f"Bad arguments for {name}: {e}"
    except Exception as e:  # tool failures inform the model, never kill the run
        logger.warning(f"Tool {name}({json.dumps(arguments)[:200]}) failed: {e}")
        return f"Tool {name} failed: {e}"
    logger.debug(f"tool {name} {json.dumps(arguments)[:200]} -> {len(result)} chars")
    return result
