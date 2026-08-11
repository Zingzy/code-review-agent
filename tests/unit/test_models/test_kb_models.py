"""Tests for knowledge-base models (construction only, no DB)."""

from datetime import datetime
from uuid import UUID, uuid4

from app.models.kb import CodeChunk, CodeEdge, CodeSymbol, KBRepo, KnowledgeNote


class TestKBRepo:
    def test_create_repo(self):
        repo = KBRepo(url="https://github.com/testorg/testrepo")
        assert repo.url == "https://github.com/testorg/testrepo"
        assert repo.last_indexed_sha is None
        assert repo.profile is None
        assert isinstance(repo.id, UUID)
        assert isinstance(repo.created_at, datetime)

    def test_profile_holds_dict(self):
        repo = KBRepo(url="u", profile={"stack": ["python"]})
        assert repo.profile == {"stack": ["python"]}


class TestCodeSymbol:
    def test_create_symbol(self):
        sym = CodeSymbol(
            repo_id=uuid4(),
            path="app/services/github.py",
            qualified_name="GitHubService.get_pr",
            kind="method",
            start_line=10,
            end_line=42,
            signature="(self, pr_number: int)",
            docstring="Fetch a PR.",
        )
        assert sym.kind == "method"
        assert sym.start_line == 10
        assert isinstance(sym.id, UUID)
        assert isinstance(sym.created_at, datetime)

    def test_docstring_optional(self):
        sym = CodeSymbol(
            repo_id=uuid4(),
            path="a.py",
            qualified_name="f",
            kind="function",
            start_line=1,
            end_line=2,
            signature="()",
        )
        assert sym.docstring is None


class TestCodeEdge:
    def test_create_edge(self):
        edge = CodeEdge(
            repo_id=uuid4(),
            src_qualified_name="module.caller",
            dst_name="os.path.join",
            kind="call",
        )
        assert edge.kind == "call"
        assert isinstance(edge.id, UUID)
        assert isinstance(edge.created_at, datetime)


class TestCodeChunk:
    def test_create_chunk(self):
        chunk = CodeChunk(
            repo_id=uuid4(),
            path="a.py",
            symbol="MyClass",
            start_line=1,
            end_line=30,
            content="class MyClass: ...",
        )
        assert chunk.embedding is None
        assert chunk.content == "class MyClass: ..."
        assert isinstance(chunk.id, UUID)
        assert isinstance(chunk.created_at, datetime)


class TestKnowledgeNote:
    def test_create_note(self):
        note = KnowledgeNote(
            repo_id=uuid4(),
            layer="rationale",
            claim="Never retry on 4xx because the API bans us.",
            source="app/services/github.py:12@abc1234567",
            trust=0.5,
        )
        assert note.layer == "rationale"
        assert note.trust == 0.5
        assert note.embedding is None
        assert isinstance(note.id, UUID)
        assert isinstance(note.created_at, datetime)
