"""
Comment and agent-docs miner.

Pure functions extracting knowledge notes: why-comments (rationale) from
Python source via `tokenize`, and convention sections from agent docs
(AGENTS.md, CLAUDE.md, editor rules). Malformed input never raises.
"""

import io
import re
import tokenize
from dataclasses import dataclass
from pathlib import Path

from app.utils.logger import logger

# Comments worth remembering explain *why*; these markers separate them
# from plain what-comments.
WHY_PATTERN = re.compile(
    r"\b(HACK|FIXME|TODO|XXX|WARNING|NOTE|SAFETY|workaround|careful|"
    r"don'?t|do not|must not|never|because|otherwise|intentional)\b",
    re.I,
)

# Instruction files for coding agents, checked relative to the repo root.
AGENT_DOCS = [
    "AGENTS.md",
    "CLAUDE.md",
    ".cursor/rules",
    ".cursorrules",
    ".windsurfrules",
]

# Comments shorter than this are noise even when they match WHY_PATTERN.
_MIN_CLAIM_CHARS = 20

# Agent-doc sections are capped so one giant section can't flood the KB.
_MAX_SECTION_CHARS = 1500

_HEADING = re.compile(r"^#{1,6}\s")


@dataclass
class NoteRec:
    """One mined knowledge note."""

    layer: str  # convention | rationale | operational
    claim: str
    source: str
    trust: float


def mine_comments(path: str, source: str, sha: str) -> list[NoteRec]:
    """Extract why-comments from Python source as rationale notes.

    Consecutive comment lines merge into one note; only merged texts of
    at least 20 chars matching WHY_PATTERN survive. Tokenize failures
    log a warning and yield no notes — mining never breaks indexing.
    """
    blocks: list[tuple[int, list[str]]] = []  # (first_line, comment texts)
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type != tokenize.COMMENT:
                continue
            line = token.start[0]
            text = token.string.lstrip("#").strip()
            if blocks and line == blocks[-1][0] + len(blocks[-1][1]):
                blocks[-1][1].append(text)
            else:
                blocks.append((line, [text]))
    except Exception as e:
        logger.warning(f"KB miner could not tokenize {path}: {e}")
        return []

    notes = []
    for first_line, texts in blocks:
        claim = " ".join(t for t in texts if t)
        if len(claim) >= _MIN_CLAIM_CHARS and WHY_PATTERN.search(claim):
            notes.append(
                NoteRec(
                    layer="rationale",
                    claim=claim,
                    source=f"{path}:{first_line}@{sha[:10]}",
                    trust=0.5,
                )
            )
    return notes


def _split_sections(text: str) -> list[str]:
    """Split markdown into sections at headings; drop empty ones."""
    sections: list[list[str]] = [[]]
    for line in text.splitlines():
        if _HEADING.match(line):
            sections.append([])
        sections[-1].append(line)
    return [body for section in sections if (body := "\n".join(section).strip())]


def mine_agent_docs(root_dir: str) -> list[NoteRec]:
    """Extract convention notes from agent instruction docs under root.

    Each AGENT_DOCS entry may be a file or a directory of .md files; one
    note per non-empty section (heading + body, capped 1500 chars).
    Unreadable docs log a warning and are skipped.
    """
    root = Path(root_dir)
    notes = []
    for entry in AGENT_DOCS:
        target = root / entry
        if target.is_dir():
            doc_paths = sorted(target.glob("*.md"))
        elif target.is_file():
            doc_paths = [target]
        else:
            continue
        for doc_path in doc_paths:
            try:
                text = doc_path.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                logger.warning(f"KB miner could not read {doc_path}: {e}")
                continue
            source = doc_path.relative_to(root).as_posix()
            for section in _split_sections(text):
                notes.append(
                    NoteRec(
                        layer="convention",
                        claim=section[:_MAX_SECTION_CHARS],
                        source=source,
                        trust=0.9,
                    )
                )
    return notes
