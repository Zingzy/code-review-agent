"""RRF fusion and the hybrid kb_search over mocked sessions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.services.kb.search import build_file_query, kb_search, rrf_fuse

REPO_ID = uuid4()


class TestRRFFuse:
    def test_empty_rankings(self):
        assert rrf_fuse([]) == []
        assert rrf_fuse([[], []]) == []

    def test_single_ranking_preserves_order(self):
        assert rrf_fuse([["a", "b", "c"]]) == ["a", "b", "c"]

    def test_item_in_multiple_rankings_wins(self):
        # "b" is ranked in both lists; 1/60 + 1/61 beats a lone 1/60.
        assert rrf_fuse([["a", "b"], ["b", "c"]])[0] == "b"

    def test_scores_follow_reciprocal_rank(self):
        # First place in one ranking beats second place in two rankings:
        # 1/60 > 1/61 + 1/61.
        fused = rrf_fuse([["a", "b"], ["c", "b"]])
        assert fused[0] == "b"
        assert set(fused) == {"a", "b", "c"}


def chunk_row(id, path="app/x.py", symbol="f", content="def f(): pass"):
    return SimpleNamespace(
        id=id,
        path=path,
        symbol=symbol,
        start_line=1,
        end_line=3,
        content=content,
        rank_score=0.5,
        distance=0.1,
    )


def note_row(id, claim="Use loguru everywhere.", source="AGENTS.md"):
    return SimpleNamespace(
        id=id, claim=claim, source=source, rank_score=0.4, distance=0.2
    )


def symbol_row(id, qualified_name="Foo.bar"):
    return SimpleNamespace(
        id=id,
        path="app/foo.py",
        qualified_name=qualified_name,
        kind="method",
        start_line=10,
        end_line=20,
        signature="(self)",
        docstring="does bar",
    )


def make_session(results):
    """Session whose execute() yields the given row lists in order."""
    session = MagicMock()
    packaged = []
    for rows in results:
        result = MagicMock()
        result.all.return_value = rows
        packaged.append(result)
    session.execute = AsyncMock(side_effect=packaged)
    return session


class TestKBSearch:
    @pytest.mark.asyncio
    async def test_fts_only_runs_three_queries(self):
        c1 = chunk_row(uuid4())
        session = make_session([[c1], [], []])

        hits = await kb_search(session, REPO_ID, "greet")

        assert session.execute.await_count == 3  # fts chunks, fts notes, symbols
        assert len(hits) == 1
        assert hits[0]["kind"] == "chunk"
        assert hits[0]["path"] == "app/x.py"
        assert hits[0]["source"] == "app/x.py:1-3"
        assert hits[0]["score"] > 0

    @pytest.mark.asyncio
    async def test_vector_ranker_added_with_embedding(self):
        session = make_session([[], [], [], [], []])

        await kb_search(session, REPO_ID, "greet", query_embedding=[0.1, 0.2])

        assert session.execute.await_count == 5

    @pytest.mark.asyncio
    async def test_hit_in_both_rankers_ranks_first(self):
        both = chunk_row(uuid4(), symbol="hot")
        fts_only = chunk_row(uuid4(), symbol="cold")
        session = make_session([[fts_only, both], [], [both], [], []])

        hits = await kb_search(
            session, REPO_ID, "greet", query_embedding=[0.1, 0.2]
        )

        assert hits[0]["symbol_or_claim"] == "hot"

    @pytest.mark.asyncio
    async def test_note_and_symbol_hits_shaped(self):
        n = note_row(uuid4())
        s = symbol_row(uuid4())
        session = make_session([[], [n], [s]])

        hits = await kb_search(session, REPO_ID, "loguru")

        kinds = {h["kind"] for h in hits}
        assert kinds == {"note", "symbol"}
        note_hit = next(h for h in hits if h["kind"] == "note")
        assert note_hit["source"] == "AGENTS.md"
        assert "loguru" in note_hit["snippet"]
        symbol_hit = next(h for h in hits if h["kind"] == "symbol")
        assert symbol_hit["symbol_or_claim"] == "Foo.bar"
        assert symbol_hit["source"] == "app/foo.py:10"

    @pytest.mark.asyncio
    async def test_snippet_capped_at_400_chars(self):
        c = chunk_row(uuid4(), content="x" * 5000)
        session = make_session([[c], [], []])

        hits = await kb_search(session, REPO_ID, "x")

        assert len(hits[0]["snippet"]) <= 400

    @pytest.mark.asyncio
    async def test_top_k_cap(self):
        rows = [chunk_row(uuid4(), symbol=f"s{i}") for i in range(6)]
        session = make_session([rows, [], []])

        hits = await kb_search(session, REPO_ID, "s", k=2)

        assert len(hits) == 2


class TestBuildFileQuery:
    def test_stem_plus_changed_symbols(self):
        patch = (
            "@@ -1,3 +1,5 @@ def outer(self):\n"
            "+def added_func(x):\n"
            "-class RemovedThing:\n"
            "+    return x\n"
        )
        query = build_file_query("app/services/payment.py", patch)
        assert "payment" in query
        assert "added_func" in query
        assert "RemovedThing" in query
        assert "outer" in query

    def test_no_patch_returns_stem(self):
        assert build_file_query("app/models/user.py", None) == "user"

    def test_duplicate_symbols_deduped(self):
        patch = "+def f():\n-def f():\n"
        assert build_file_query("a.py", patch).split().count("f") == 1
