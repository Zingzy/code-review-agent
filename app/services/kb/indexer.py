"""
Stdlib AST indexer.

Pure functions turning Python source into symbols (functions, classes,
methods), unresolved call/import edges, and AST-boundary chunks for the
knowledge base. Uses `ast` only — no repository code is executed, and
malformed files never break indexing.
"""

import ast
import os
from dataclasses import dataclass, field
from typing import Iterator, Optional

from app.utils.logger import logger

# Directory names never worth indexing (VCS internals, virtualenvs, caches).
_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    ".env",
    "__pycache__",
    "node_modules",
    "site-packages",
    ".tox",
}

# Symbol name for the module-level chunk of a file.
MODULE_SYMBOL = "<module>"

# Minimum lines of module-level code (outside defs) that earn a module chunk.
_MODULE_CHUNK_MIN_LINES = 5


@dataclass
class SymbolRec:
    """One discovered function, class, or method."""

    path: str
    qualified_name: str
    kind: str  # function | class | method
    start_line: int
    end_line: int
    signature: str
    docstring: Optional[str]


@dataclass
class EdgeRec:
    """One unresolved call or import reference."""

    src_qualified_name: str
    dst_name: str
    kind: str  # call | import


@dataclass
class ChunkRec:
    """One AST-boundary source chunk."""

    path: str
    symbol: str
    start_line: int
    end_line: int
    content: str


@dataclass
class ParsedFile:
    """Everything the indexer extracted from a single file."""

    symbols: list[SymbolRec] = field(default_factory=list)
    edges: list[EdgeRec] = field(default_factory=list)
    chunks: list[ChunkRec] = field(default_factory=list)


def _module_qualname(path: str) -> str:
    """Dotted module name for a relative file path ("pkg/mod.py" -> "pkg.mod")."""
    name = path[:-3] if path.endswith(".py") else path
    name = name.replace(os.sep, "/").strip("/")
    if name.endswith("/__init__"):
        name = name[: -len("/__init__")]
    return name.replace("/", ".")


def _call_name(func: ast.expr) -> Optional[str]:
    """Dotted callee name for a Call's func node, or None if unresolvable."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        base = _call_name(func.value)
        return f"{base}.{func.attr}" if base else None
    return None


def parse_python_file(path: str, source: str) -> ParsedFile:
    """Extract symbols, edges, and chunks from one Python source file.

    Malformed source is tolerated: a syntax error logs a warning and
    yields an empty ParsedFile so indexing of the repo continues.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as e:
        logger.warning(f"KB indexer skipping unparseable file {path}: {e}")
        return ParsedFile()

    parsed = ParsedFile()
    module_qualname = _module_qualname(path)

    def visit(node: ast.AST, name_stack: list[str], class_stack: list[bool]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qualified = ".".join([*name_stack, child.name])
                if isinstance(child, ast.ClassDef):
                    kind = "class"
                    signature = ""
                else:
                    kind = "method" if (class_stack and class_stack[-1]) else "function"
                    signature = f"({ast.unparse(child.args)})"
                parsed.symbols.append(
                    SymbolRec(
                        path=path,
                        qualified_name=qualified,
                        kind=kind,
                        start_line=child.lineno,
                        end_line=child.end_lineno or child.lineno,
                        signature=signature,
                        docstring=ast.get_docstring(child),
                    )
                )
                visit(child, [*name_stack, child.name], [*class_stack, kind == "class"])
            elif isinstance(child, ast.Import):
                src = ".".join(name_stack) or module_qualname
                for alias in child.names:
                    parsed.edges.append(EdgeRec(src, alias.name, "import"))
            elif isinstance(child, ast.ImportFrom):
                src = ".".join(name_stack) or module_qualname
                for alias in child.names:
                    dst = f"{child.module}.{alias.name}" if child.module else alias.name
                    parsed.edges.append(EdgeRec(src, dst, "import"))
            else:
                if isinstance(child, ast.Call):
                    callee = _call_name(child.func)
                    if callee:
                        src = ".".join(name_stack) or module_qualname
                        parsed.edges.append(EdgeRec(src, callee, "call"))
                visit(child, name_stack, class_stack)

    visit(tree, [], [])

    # One chunk per top-level def/class (methods stay inside their class chunk).
    def_lines: set[int] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            content = ast.get_source_segment(source, node)
            if content is None:
                continue
            end_line = node.end_lineno or node.lineno
            def_lines.update(range(node.lineno, end_line + 1))
            parsed.chunks.append(
                ChunkRec(
                    path=path,
                    symbol=node.name,
                    start_line=node.lineno,
                    end_line=end_line,
                    content=content,
                )
            )

    # One module chunk when non-trivial code lives outside defs.
    lines = source.splitlines()
    module_lines = [
        line
        for lineno, line in enumerate(lines, start=1)
        if lineno not in def_lines and line.strip()
    ]
    if len(module_lines) > _MODULE_CHUNK_MIN_LINES:
        parsed.chunks.append(
            ChunkRec(
                path=path,
                symbol=MODULE_SYMBOL,
                start_line=1,
                end_line=len(lines),
                content="\n".join(module_lines),
            )
        )

    return parsed


def walk_repo(root_dir: str, max_file_kb: int) -> Iterator[tuple[str, str]]:
    """Yield (relative_path, source) for *.py under root, skipping
    .git/, virtualenvs, and files over the size cap."""
    max_bytes = max_file_kb * 1024
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            full_path = os.path.join(dirpath, filename)
            rel_path = os.path.relpath(full_path, root_dir)
            try:
                if os.path.getsize(full_path) > max_bytes:
                    logger.debug(f"KB indexer skipping oversized file {rel_path}")
                    continue
                with open(full_path, encoding="utf-8", errors="replace") as f:
                    yield rel_path, f.read()
            except OSError as e:
                logger.warning(f"KB indexer could not read {rel_path}: {e}")
