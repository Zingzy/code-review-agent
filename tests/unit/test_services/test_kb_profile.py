"""LLM-generated repository convention profile."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.kb.profile import RepoProfile, generate_profile
from app.utils.exceptions import LLMAnalysisError

PROFILE = RepoProfile(
    stack=["python", "fastapi"],
    conventions=["use loguru"],
    never_do=["never print"],
    testing="pytest under tests/unit",
)


def make_llm_service(structured=None):
    return SimpleNamespace(
        structured=structured or AsyncMock(return_value=PROFILE)
    )


def write_files(tmp_path, count=3, lines=5):
    for i in range(count):
        body = "\n".join(f"x{n} = {n}" for n in range(lines))
        (tmp_path / f"mod{i}.py").write_text(f"# module {i}\n{body}\n")


@pytest.mark.asyncio
async def test_returns_profile_dict(tmp_path):
    write_files(tmp_path)
    service = make_llm_service()

    profile = await generate_profile(service, str(tmp_path), sample_files=15)

    assert profile == PROFILE.model_dump()


@pytest.mark.asyncio
async def test_uses_profile_tier_and_repo_profile_model(tmp_path):
    write_files(tmp_path)
    service = make_llm_service()

    await generate_profile(service, str(tmp_path), sample_files=15)

    kwargs = service.structured.await_args.kwargs
    call_args = service.structured.await_args.args
    assert kwargs.get("tier", None) == "profile" or "profile" in call_args
    assert (
        kwargs.get("response_model", None) is RepoProfile
        or RepoProfile in call_args
    )


@pytest.mark.asyncio
async def test_prompt_includes_samples_and_readme(tmp_path):
    write_files(tmp_path)
    (tmp_path / "README.md").write_text("# Payments service\nHandles billing.")
    service = make_llm_service()

    await generate_profile(service, str(tmp_path), sample_files=15)

    messages = service.structured.await_args.args[0]
    user_content = messages[-1]["content"]
    assert "mod0.py" in user_content
    assert "Payments service" in user_content


@pytest.mark.asyncio
async def test_sample_count_capped(tmp_path):
    write_files(tmp_path, count=10)
    service = make_llm_service()

    await generate_profile(service, str(tmp_path), sample_files=3)

    user_content = service.structured.await_args.args[0][-1]["content"]
    assert sum(1 for i in range(10) if f"mod{i}.py" in user_content) <= 3


@pytest.mark.asyncio
async def test_file_heads_capped_at_80_lines(tmp_path):
    body = "\n".join(f"line_{n} = {n}" for n in range(200))
    (tmp_path / "big.py").write_text(body)
    service = make_llm_service()

    await generate_profile(service, str(tmp_path), sample_files=15)

    user_content = service.structured.await_args.args[0][-1]["content"]
    assert "line_10 " in user_content
    assert "line_150 " not in user_content


@pytest.mark.asyncio
async def test_provider_failure_propagates(tmp_path):
    write_files(tmp_path)
    service = make_llm_service(
        structured=AsyncMock(side_effect=LLMAnalysisError("provider down"))
    )

    with pytest.raises(LLMAnalysisError):
        await generate_profile(service, str(tmp_path), sample_files=15)
