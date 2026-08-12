"""Stdlib AST indexer: symbols, edges, and chunks from Python source."""

import textwrap

from app.services.kb.indexer import parse_python_file, walk_repo


def _parse(source: str, path: str = "pkg/mod.py"):
    return parse_python_file(path, textwrap.dedent(source))


class TestSymbols:
    def test_nested_class_methods_get_qualified_names(self):
        parsed = _parse(
            """
            class Greeter:
                \"\"\"Says hello.\"\"\"

                def greet(self, name: str) -> str:
                    \"\"\"Greet someone.\"\"\"
                    return f"hi {name}"
            """
        )
        by_name = {s.qualified_name: s for s in parsed.symbols}
        assert by_name["Greeter"].kind == "class"
        assert by_name["Greeter"].docstring == "Says hello."
        method = by_name["Greeter.greet"]
        assert method.kind == "method"
        assert "name: str" in method.signature
        assert method.docstring == "Greet someone."
        assert method.start_line < method.end_line

    def test_async_def_found(self):
        parsed = _parse(
            """
            async def fetch(url):
                return url
            """
        )
        names = {s.qualified_name for s in parsed.symbols}
        assert "fetch" in names
        assert next(s for s in parsed.symbols if s.qualified_name == "fetch").kind == (
            "function"
        )

    def test_symbol_path_recorded(self):
        parsed = _parse("def f():\n    pass\n", path="a/b.py")
        assert parsed.symbols[0].path == "a/b.py"


class TestEdges:
    def test_call_edge_extracted(self):
        parsed = _parse(
            """
            import os

            def caller():
                os.path.join("a", "b")
            """
        )
        call_edges = [e for e in parsed.edges if e.kind == "call"]
        assert any(
            e.src_qualified_name == "caller" and e.dst_name == "os.path.join"
            for e in call_edges
        )

    def test_import_edges(self):
        parsed = _parse(
            """
            import os
            from pathlib import Path
            """,
            path="pkg/mod.py",
        )
        import_edges = {(e.src_qualified_name, e.dst_name) for e in parsed.edges}
        assert ("pkg.mod", "os") in import_edges
        assert ("pkg.mod", "pathlib.Path") in import_edges

    def test_unresolvable_call_skipped(self):
        parsed = _parse(
            """
            def f(fns):
                fns[0]()
            """
        )
        assert [e for e in parsed.edges if e.kind == "call"] == []


class TestChunks:
    def test_one_chunk_per_top_level_def_methods_stay_inside(self):
        parsed = _parse(
            """
            class C:
                def m(self):
                    return 1

            def f():
                return 2
            """
        )
        symbols = [c.symbol for c in parsed.chunks]
        assert "C" in symbols
        assert "f" in symbols
        assert "C.m" not in symbols
        class_chunk = next(c for c in parsed.chunks if c.symbol == "C")
        assert "def m(self):" in class_chunk.content

    def test_module_chunk_for_nontrivial_module_code(self):
        parsed = _parse(
            """
            A = 1
            B = 2
            C = 3
            D = 4
            E = 5
            F = 6
            """
        )
        assert any(c.symbol == "<module>" for c in parsed.chunks)

    def test_no_module_chunk_for_trivial_module_code(self):
        parsed = _parse(
            """
            def f():
                return 1
            """
        )
        assert not any(c.symbol == "<module>" for c in parsed.chunks)


class TestMalformed:
    def test_syntax_error_returns_empty_parsed_file(self):
        parsed = parse_python_file("bad.py", "def broken(:\n")
        assert parsed.symbols == []
        assert parsed.edges == []
        assert parsed.chunks == []


class TestWalkRepo:
    def test_yields_python_files_and_skips_git_and_oversized(self, tmp_path):
        (tmp_path / "keep.py").write_text("x = 1\n")
        (tmp_path / "note.txt").write_text("not python\n")
        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "hook.py").write_text("x = 1\n")
        venv_dir = tmp_path / ".venv" / "lib"
        venv_dir.mkdir(parents=True)
        (venv_dir / "vendored.py").write_text("x = 1\n")
        (tmp_path / "big.py").write_text("# pad\n" * 100_000)

        files = dict(walk_repo(str(tmp_path), max_file_kb=64))
        assert files == {"keep.py": "x = 1\n"}
