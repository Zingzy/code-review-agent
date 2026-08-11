"""The prompt must be diff-first: patch, PR intent, questioning section."""

from app.services.llm_service import LLMService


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


def test_prompt_contains_patch_and_intent():
    prompt = make_prompt()
    assert "@@ -1 +1 @@" in prompt
    assert "Fix printing" in prompt
    assert "Prints 1 instead of 0" in prompt


def test_prompt_instructs_diff_first_review():
    prompt = make_prompt()
    assert "review the change" in prompt.lower()


def test_prompt_contains_questioning_section():
    prompt = make_prompt()
    assert "simplest version" in prompt.lower()


def test_prompt_without_patch_falls_back_to_full_file():
    prompt = make_prompt(patch=None, pr_context=None)
    assert "print(1)" in prompt
