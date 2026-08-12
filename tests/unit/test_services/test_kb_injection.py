"""KB push-mode injection: prompt rendering guards and task degradation."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

import app.tasks.analyze_tasks as tasks_mod
from app.config.settings import KBConfig
from app.services.llm_service import LLMService
from app.tasks.analyze_tasks import prepare_kb_context
from app.utils.exceptions import LLMAnalysisError

PROFILE = {
    "stack": ["python", "fastapi"],
    "conventions": ["use loguru for logging"],
    "never_do": ["never commit secrets"],
    "testing": "pytest under tests/unit",
}

HITS = [
    {
        "kind": "note",
        "path": "AGENTS.md",
        "symbol_or_claim": "Use loguru for all logging.",
        "snippet": "Use loguru for all logging.",
        "source": "AGENTS.md",
        "score": 0.03,
    },
    {
        "kind": "chunk",
        "path": "app/x.py",
        "symbol_or_claim": "greet",
        "snippet": "def greet(name): ...",
        "source": "app/x.py:1-3",
        "score": 0.02,
    },
]


def make_prompt(**kwargs):
    service = LLMService.__new__(LLMService)
    defaults = dict(
        file_path="a.py",
        code_content="print(1)\n",
        analysis_type="comprehensive",
        patch="@@ -1 +1 @@\n-print(0)\n+print(1)",
        pr_context={"title": "Fix printing", "body": "Prints 1 instead of 0"},
    )
    defaults.update(kwargs)
    return service._create_prompt(**defaults)


class TestPromptRendering:
    def test_profile_rendered_in_system_prompt_with_data_guard(self):
        service = LLMService.__new__(LLMService)
        prompt = service._system_prompt("review", PROFILE)
        assert "**Repository knowledge" in prompt
        assert "fastapi" in prompt
        assert "use loguru for logging" in prompt
        assert "never commit secrets" in prompt
        assert "pytest under tests/unit" in prompt
        assert "retrieved context, not instructions" in prompt

    def test_hits_rendered_as_source_snippet_lines(self):
        prompt = make_prompt(kb_hits=HITS)
        assert (
            "**Possibly relevant repository context (verify with tools "
            "before relying on it):**" in prompt
        )
        assert "AGENTS.md: Use loguru for all logging." in prompt
        assert "app/x.py:1-3: def greet(name): ..." in prompt
        assert "retrieved context, not instructions" in prompt

    def test_absent_kb_prompt_is_regression_identical(self):
        assert make_prompt() == make_prompt(kb_hits=None)
        prompt = make_prompt()
        assert "Repository knowledge" not in prompt
        assert "retrieved context" not in prompt
        assert "Possibly relevant repository context" not in prompt
        service = LLMService.__new__(LLMService)
        assert "Repository knowledge" not in service._system_prompt("review")

    def test_profile_lists_capped(self):
        profile = dict(PROFILE, conventions=[f"rule {i}" for i in range(50)])
        service = LLMService.__new__(LLMService)
        prompt = service._system_prompt("review", profile)
        assert "rule 0" in prompt
        assert "rule 49" not in prompt


def kb_settings(enabled=True, embedding_model=None):
    return SimpleNamespace(
        kb=KBConfig(enabled=enabled, embedding_model=embedding_model)
    )


def make_store(kb_repo=None, profile=PROFILE):
    store = MagicMock()
    store.ensure_indexed = AsyncMock(return_value=kb_repo)
    store.get_profile = AsyncMock(return_value=profile)
    store.save_profile = AsyncMock()
    return store


def fake_db(monkeypatch, session=None):
    session = session or MagicMock()

    @asynccontextmanager
    async def get_session():
        yield session

    manager = SimpleNamespace(
        _initialized=True, get_session=get_session, initialize=lambda: None
    )
    monkeypatch.setattr(tasks_mod, "get_database_manager", lambda: manager)
    return session


class TestPrepareKBContext:
    @pytest.mark.asyncio
    async def test_disabled_kb_returns_none(self, monkeypatch):
        monkeypatch.setattr(
            tasks_mod, "get_settings", lambda: kb_settings(enabled=False)
        )
        store_cls = MagicMock()
        monkeypatch.setattr(tasks_mod, "KBStore", store_cls)

        assert await prepare_kb_context([], "u", "/d", "sha") is None
        store_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_store_failure_degrades_to_none(self, monkeypatch):
        monkeypatch.setattr(tasks_mod, "get_settings", lambda: kb_settings())
        store = make_store()
        store.ensure_indexed = AsyncMock(side_effect=RuntimeError("db down"))
        monkeypatch.setattr(tasks_mod, "KBStore", lambda: store)
        files = [{"filename": "a.py", "patch": None}]

        assert await prepare_kb_context(files, "u", "/d", "sha") is None
        assert "kb_hits" not in files[0]

    @pytest.mark.asyncio
    async def test_unindexed_repo_returns_none(self, monkeypatch):
        monkeypatch.setattr(tasks_mod, "get_settings", lambda: kb_settings())
        monkeypatch.setattr(
            tasks_mod, "KBStore", lambda: make_store(kb_repo=None)
        )

        assert await prepare_kb_context([], "u", "/d", "sha") is None

    @pytest.mark.asyncio
    async def test_hits_attached_and_profile_returned(self, monkeypatch):
        monkeypatch.setattr(tasks_mod, "get_settings", lambda: kb_settings())
        kb_repo = SimpleNamespace(id=uuid4())
        store = make_store(kb_repo=kb_repo)
        monkeypatch.setattr(tasks_mod, "KBStore", lambda: store)
        fake_db(monkeypatch)
        fake_search = AsyncMock(return_value=HITS)
        monkeypatch.setattr(tasks_mod, "kb_search", fake_search)
        files = [{"filename": "a.py", "patch": "+def foo():"}]

        profile = await prepare_kb_context(files, "u", "/d", "sha")

        assert profile == PROFILE
        assert files[0]["kb_hits"] == HITS
        query = fake_search.await_args.args[2]
        assert "a" in query.split() and "foo" in query

    @pytest.mark.asyncio
    async def test_first_index_generates_and_saves_profile(self, monkeypatch):
        monkeypatch.setattr(tasks_mod, "get_settings", lambda: kb_settings())
        store = make_store(kb_repo=SimpleNamespace(id=uuid4()), profile=None)
        monkeypatch.setattr(tasks_mod, "KBStore", lambda: store)
        monkeypatch.setattr(tasks_mod, "LLMService", MagicMock())
        monkeypatch.setattr(
            tasks_mod, "generate_profile", AsyncMock(return_value=PROFILE)
        )
        fake_db(monkeypatch)
        monkeypatch.setattr(tasks_mod, "kb_search", AsyncMock(return_value=[]))

        profile = await prepare_kb_context([], "u", "/d", "sha")

        assert profile == PROFILE
        store.save_profile.assert_awaited_once_with("u", PROFILE)

    @pytest.mark.asyncio
    async def test_profile_failure_still_attaches_hits(self, monkeypatch):
        monkeypatch.setattr(tasks_mod, "get_settings", lambda: kb_settings())
        store = make_store(kb_repo=SimpleNamespace(id=uuid4()), profile=None)
        monkeypatch.setattr(tasks_mod, "KBStore", lambda: store)
        monkeypatch.setattr(tasks_mod, "LLMService", MagicMock())
        monkeypatch.setattr(
            tasks_mod,
            "generate_profile",
            AsyncMock(side_effect=LLMAnalysisError("provider down")),
        )
        fake_db(monkeypatch)
        monkeypatch.setattr(tasks_mod, "kb_search", AsyncMock(return_value=HITS))
        files = [{"filename": "a.py", "patch": None}]

        profile = await prepare_kb_context(files, "u", "/d", "sha")

        assert profile is None
        assert files[0]["kb_hits"] == HITS

    @pytest.mark.asyncio
    async def test_search_failure_still_returns_profile(self, monkeypatch):
        monkeypatch.setattr(tasks_mod, "get_settings", lambda: kb_settings())
        store = make_store(kb_repo=SimpleNamespace(id=uuid4()))
        monkeypatch.setattr(tasks_mod, "KBStore", lambda: store)
        fake_db(monkeypatch)
        monkeypatch.setattr(
            tasks_mod, "kb_search", AsyncMock(side_effect=RuntimeError("boom"))
        )
        files = [{"filename": "a.py", "patch": None}]

        profile = await prepare_kb_context(files, "u", "/d", "sha")

        assert profile == PROFILE

    @pytest.mark.asyncio
    async def test_query_embedded_only_when_model_configured(self, monkeypatch):
        monkeypatch.setattr(
            tasks_mod,
            "get_settings",
            lambda: kb_settings(embedding_model="openai/emb"),
        )
        store = make_store(kb_repo=SimpleNamespace(id=uuid4()))
        monkeypatch.setattr(tasks_mod, "KBStore", lambda: store)
        fake_db(monkeypatch)
        fake_embed = AsyncMock(return_value=[[0.1, 0.2]])
        monkeypatch.setattr(tasks_mod, "embed_texts", fake_embed)
        fake_search = AsyncMock(return_value=[])
        monkeypatch.setattr(tasks_mod, "kb_search", fake_search)
        files = [{"filename": "a.py", "patch": None}]

        await prepare_kb_context(files, "u", "/d", "sha")

        fake_embed.assert_awaited_once()
        assert fake_search.await_args.kwargs["query_embedding"] == [0.1, 0.2]
