"""
Read-only investigation tools the reviewer can call over a workspace.

All tools return plain strings (the model consumes them verbatim) and are
hard-capped in size. Nothing here executes repository code.
"""

import json
import subprocess
from pathlib import Path
from typing import Any, Dict

from app.services.workspace import Workspace
from app.utils.logger import logger

MAX_OUTPUT_CHARS = 8000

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
                    "glob": {"type": "string", "description": "Optional file glob, e.g. '*.py'"},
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
]


def _resolve(root_dir: str, rel_path: str) -> Path | None:
    candidate = (Path(root_dir) / rel_path).resolve()
    return candidate if candidate.is_relative_to(Path(root_dir).resolve()) else None


def _cap(text: str) -> str:
    if len(text) > MAX_OUTPUT_CHARS:
        return text[:MAX_OUTPUT_CHARS] + "\n... (truncated)"
    return text


def grep(ws: Workspace, pattern: str, glob: str | None = None, max_results: int = 30) -> str:
    cmd = ["rg", "-n", "--no-heading", "--color", "never", "-m", str(max_results)]
    if glob:
        cmd += ["-g", glob]
    cmd += ["-e", pattern, "."]
    try:
        result = subprocess.run(
            cmd, cwd=ws.head_dir, capture_output=True, text=True, timeout=30
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return f"grep unavailable: {e}"
    if result.returncode == 1:
        return "No matches found."
    if result.returncode != 0:
        return f"grep error: {result.stderr.strip()[:500]}"
    return _cap(result.stdout)


def _read(root_dir: str, path: str, start_line: int | None, end_line: int | None) -> str:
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


def read_file(ws: Workspace, path: str, start_line: int | None = None, end_line: int | None = None) -> str:
    return _read(ws.head_dir, path, start_line, end_line)


def read_base(ws: Workspace, path: str, start_line: int | None = None, end_line: int | None = None) -> str:
    return _read(ws.base_dir, path, start_line, end_line)


_HANDLERS = {"grep": grep, "read_file": read_file, "read_base": read_base}


def execute_tool(ws: Workspace, name: str, arguments: Dict[str, Any]) -> str:
    """Dispatch one model tool call; never raises — errors go back as text."""
    handler = _HANDLERS.get(name)
    if handler is None:
        return f"Unknown tool: {name}"
    try:
        result = handler(ws, **arguments)
    except TypeError as e:
        return f"Bad arguments for {name}: {e}"
    except Exception as e:  # tool failures inform the model, never kill the run
        logger.warning(f"Tool {name}({json.dumps(arguments)[:200]}) failed: {e}")
        return f"Tool {name} failed: {e}"
    logger.debug(f"tool {name} {json.dumps(arguments)[:200]} -> {len(result)} chars")
    return result
