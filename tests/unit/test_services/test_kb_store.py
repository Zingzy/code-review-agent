"""Batched optional embeddings and the KB persistence layer (mocked sessions)."""

import textwrap
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import Delete

import app.services.kb.embeddings as embeddings_mod
import app.services.kb.store as store_mod
from app.config.settings import KBConfig
from app.models.kb import KBRepo
from app.services.kb.embeddings import embed_texts
from app.services.kb.store import KBStore

HEAD_SHA = "abcdef0123456789"


def embedding_response(n):
    return SimpleNamespace(data=[{"embedding": [0.1, 0.2]} for _ in range(n)])


class TestEmbedTexts:
    @pytest.mark.asyncio
    async def test_batches_of_64(self, monkeypatch):
        fake = AsyncMock(
            side_effect=lambda **kw: embedding_response(len(kw["input"]))
        )
        monkeypatch.setattr(embeddings_mod.litellm, "aembedding", fake)

        vectors = await embed_texts(["t"] * 130, "openai/emb", 8)

        assert vectors is not None and len(vectors) == 130
        assert fake.await_count == 3
        assert all(
            len(call.kwargs["input"]) <= 64 for call in fake.await_args_list
        )

    @pytest.mark.asyncio
    async def test_failure_returns_none(self, monkeypatch):
        fake = AsyncMock(side_effect=RuntimeError("no api key"))
        monkeypatch.setattr(embeddings_mod.litellm, "aembedding", fake)

        assert await embed_texts(["a", "b"], "openai/emb", 8) is None

    @pytest.mark.asyncio
    async def test_empty_input_short_circuits(self, monkeypatch):
        fake = AsyncMock()
        monkeypatch.setattr(embeddings_mod.litellm, "aembedding", fake)

        assert await embed_texts([], "openai/emb", 8) == []
        fake.assert_not_awaited()


def make_session(repo=None):
    session = MagicMock()
    result = MagicMock()
    result.scalars.return_value.first.return_value = repo
    session.execute = AsyncMock(return_value=result)
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    return session


def make_factory(session):
    @asynccontextmanager
    async def factory():
        yield session

    return factory


def write_repo(tmp_path):
    (tmp_path / "a.py").write_text(
        textwrap.dedent(
            """
            # HACK: retry twice because the API drops the first request
            def greet(name):
                return f"hi {name}"
            """
        )
    )
    (tmp_path / "AGENTS.md").write_text("## Conventions\n\nUse loguru everywhere.")


class TestEnsureIndexed:
    @pytest.mark.asyncio
    async def test_same_sha_short_circuits(self, tmp_path):
        repo = KBRepo(url="https://github.com/o/r", last_indexed_sha=HEAD_SHA)
        session = make_session(repo)
        store = KBStore(make_factory(session))

        result = await store.ensure_indexed(
            repo.url, str(tmp_path), HEAD_SHA, KBConfig()
        )

        assert result is repo
        session.add_all.assert_not_called()
        assert session.execute.await_count == 1  # only the repo lookup

    @pytest.mark.asyncio
    async def test_reindex_deletes_then_inserts(self, tmp_path):
        write_repo(tmp_path)
        repo = KBRepo(url="https://github.com/o/r", last_indexed_sha="oldsha")
        session = make_session(repo)
        store = KBStore(make_factory(session))

        result = await store.ensure_indexed(
            repo.url, str(tmp_path), HEAD_SHA, KBConfig()
        )

        assert result is repo
        assert repo.last_indexed_sha == HEAD_SHA
        deleted = {
            call.args[0].table.name
            for call in session.execute.call_args_list
            if isinstance(call.args[0], Delete)
        }
        assert deleted == {
            "code_symbols",
            "code_edges",
            "code_chunks",
            "knowledge_notes",
        }
        # Deletes come before the bulk insert.
        names = [name for name, *_ in session.mock_calls if name in ("execute", "add_all")]
        assert names.index("add_all") > max(
            i for i, n in enumerate(names) if n == "execute"
        ) - len(deleted)
        rows = session.add_all.call_args.args[0]
        tables = {type(r).__tablename__ for r in rows}
        assert {"code_symbols", "code_chunks", "knowledge_notes"} <= tables

    @pytest.mark.asyncio
    async def test_new_repo_created(self, tmp_path):
        write_repo(tmp_path)
        session = make_session(repo=None)
        store = KBStore(make_factory(session))

        result = await store.ensure_indexed(
            "https://github.com/o/new", str(tmp_path), HEAD_SHA, KBConfig()
        )

        assert result is not None
        assert result.url == "https://github.com/o/new"
        assert result.last_indexed_sha == HEAD_SHA
        session.add.assert_called()

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, tmp_path):
        session = make_session()
        session.execute = AsyncMock(side_effect=RuntimeError("db down"))
        store = KBStore(make_factory(session))

        result = await store.ensure_indexed(
            "https://github.com/o/r", str(tmp_path), HEAD_SHA, KBConfig()
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_embeddings_attached_when_model_configured(
        self, tmp_path, monkeypatch
    ):
        write_repo(tmp_path)
        fake_embed = AsyncMock(
            side_effect=lambda texts, model, dim: [[0.5] * dim for _ in texts]
        )
        monkeypatch.setattr(store_mod, "embed_texts", fake_embed)
        repo = KBRepo(url="https://github.com/o/r", last_indexed_sha="oldsha")
        session = make_session(repo)
        store = KBStore(make_factory(session))
        config = KBConfig(embedding_model="openai/emb", embedding_dim=4)

        await store.ensure_indexed(repo.url, str(tmp_path), HEAD_SHA, config)

        fake_embed.assert_awaited_once()
        rows = session.add_all.call_args.args[0]
        embedded = [r for r in rows if getattr(r, "embedding", None) is not None]
        assert embedded  # chunks and notes carry vectors

    @pytest.mark.asyncio
    async def test_no_embedding_model_stores_null_embeddings(
        self, tmp_path, monkeypatch
    ):
        write_repo(tmp_path)
        fake_embed = AsyncMock()
        monkeypatch.setattr(store_mod, "embed_texts", fake_embed)
        repo = KBRepo(url="https://github.com/o/r", last_indexed_sha="oldsha")
        session = make_session(repo)
        store = KBStore(make_factory(session))

        await store.ensure_indexed(repo.url, str(tmp_path), HEAD_SHA, KBConfig())

        fake_embed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_embedding_failure_stores_rows_without_vectors(
        self, tmp_path, monkeypatch
    ):
        write_repo(tmp_path)
        fake_embed = AsyncMock(return_value=None)
        monkeypatch.setattr(store_mod, "embed_texts", fake_embed)
        repo = KBRepo(url="https://github.com/o/r", last_indexed_sha="oldsha")
        session = make_session(repo)
        store = KBStore(make_factory(session))
        config = KBConfig(embedding_model="openai/emb", embedding_dim=4)

        result = await store.ensure_indexed(
            repo.url, str(tmp_path), HEAD_SHA, config
        )

        assert result is repo
        rows = session.add_all.call_args.args[0]
        assert rows and all(getattr(r, "embedding", None) is None for r in rows)


class TestProfile:
    @pytest.mark.asyncio
    async def test_get_profile_returns_stored_dict(self):
        repo = KBRepo(url="u", profile={"stack": ["python"]})
        store = KBStore(make_factory(make_session(repo)))

        assert await store.get_profile("u") == {"stack": ["python"]}

    @pytest.mark.asyncio
    async def test_get_profile_missing_repo_returns_none(self):
        store = KBStore(make_factory(make_session(repo=None)))

        assert await store.get_profile("u") is None

    @pytest.mark.asyncio
    async def test_save_profile_updates_repo(self):
        repo = KBRepo(url="u")
        session = make_session(repo)
        store = KBStore(make_factory(session))

        await store.save_profile("u", {"testing": "pytest"})

        assert repo.profile == {"testing": "pytest"}
        session.commit.assert_awaited()
