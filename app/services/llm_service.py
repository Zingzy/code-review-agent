"""
LLM Service for AI-powered Code Analysis

Handles all interactions with the Large Language Model (LLM) provider,
including prompt formatting, API calls, and response parsing/validation.
"""

import json
from typing import Any, Dict, List, Optional

import instructor
import litellm
from pydantic import BaseModel, Field, field_validator

from app.agents.tools.workspace_tools import TOOL_DEFINITIONS, execute_tool
from app.config.settings import get_settings
from app.models.database import IssueType, IssueSeverity
from app.services.workspace import Workspace
from app.utils.exceptions import LLMAnalysisError
from app.utils.logger import logger


# Pydantic models for structured output from LLM
class AIAnalysisIssue(BaseModel):
    """Validated issue structure for AI analysis"""

    type: IssueType = Field(..., description="The type of the issue.")
    severity: IssueSeverity = Field(..., description="The severity of the issue.")
    line: int = Field(..., description="The line number where the issue occurs.")
    description: str = Field(..., description="A description of the issue.")
    suggestion: str = Field(..., description="A suggestion to fix the issue.")

    @field_validator("type", mode="before")
    def validate_issue_type(cls, v):
        try:
            return IssueType(v.lower())
        except ValueError:
            logger.warning(f"Invalid issue type '{v}', defaulting to 'best_practice'.")
            return IssueType.BEST_PRACTICE

    @field_validator("severity", mode="before")
    def validate_issue_severity(cls, v):
        try:
            return IssueSeverity(v.lower())
        except ValueError:
            logger.warning(f"Invalid issue severity '{v}', defaulting to 'low'.")
            return IssueSeverity.LOW


class AIAnalysisResult(BaseModel):
    """Structured analysis result from the AI model"""

    issues: List[AIAnalysisIssue] = Field(
        ..., description="A list of issues found in the code."
    )


class LLMService:
    """
    Service for interacting with an OpenAI-compatible LLM.
    """

    def __init__(self, client: Any = None):
        """Initialize the LLM service.

        Args:
            client: Optional pre-built instructor client (tests inject a mock).
        """
        self.config = get_settings().llm
        self.client = client or instructor.from_litellm(litellm.acompletion)
        logger.info(f"LLM service ready, default model: {self.config.model}")

    async def analyze_code(
        self,
        file_path: str,
        code_content: str,
        analysis_type: str,
        patch: Optional[str] = None,
        pr_context: Optional[Dict[str, str]] = None,
        tier: str = "review",
        workspace: Optional[Workspace] = None,
    ) -> List[Dict[str, Any]]:
        """
        Analyze code content using the configured LLM.

        Args:
            file_path: The path of the file being analyzed.
            code_content: The content of the code to analyze.
            analysis_type: The type of analysis to perform (e.g., 'bug', 'performance').
            patch: Unified diff for this file in the PR; when present the
                review is diff-first (the change is the subject, the file is
                context).
            pr_context: PR intent — {"title": ..., "body": ...}.
            tier: Pipeline tier used to pick the model (see LLMConfig.tiers).
            workspace: Optional per-review checkout; when present the model
                may investigate it with read-only tools before answering.

        Returns:
            A list of validated issues found in the code.

        Raises:
            LLMAnalysisError: If the provider call fails. Never returns an
                empty list to mask a failure.
        """
        model = self.config.model_for(tier)
        prompt = self._create_prompt(
            file_path, code_content, analysis_type, patch, pr_context
        )

        system_content = (
            "You are an expert code reviewer. Analyze the provided code and "
            "identify issues. Respond only with the structured JSON as requested."
        )
        if workspace is not None:
            system_content += (
                " You have grep, read_file, and read_base tools over the "
                "repository checkout — verify claims against the actual code "
                "before flagging an issue."
            )
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": prompt},
        ]

        try:
            logger.debug(f"LLM {analysis_type} analysis of {file_path} via {model}")
            if workspace is not None:
                max_rounds = get_settings().agent.max_tool_rounds
                messages = await self._investigate(
                    messages, model, workspace, max_rounds
                )
                messages.append(
                    {
                        "role": "user",
                        "content": "Investigation complete. Now produce your final findings as the structured result.",
                    }
                )
            response: AIAnalysisResult = await self.structured(
                messages, AIAnalysisResult, tier=tier
            )
        except LLMAnalysisError:
            raise
        except Exception as e:
            logger.error(f"LLM call failed for {file_path} via {model}: {e}")
            raise LLMAnalysisError(
                f"LLM analysis failed for {file_path}: {e}",
                details={"model": model, "file_path": file_path},
            ) from e

        validated_issues = [issue.model_dump() for issue in response.issues]
        logger.info(
            f"LLM analysis for {file_path} found {len(validated_issues)} issues."
        )
        return validated_issues

    async def structured(
        self,
        messages: List[Dict[str, Any]],
        response_model: Any,
        tier: str = "review",
    ) -> Any:
        """One structured-output call through the shared retry/fallback stack.

        Every structured LLM call in the app goes through here so retries,
        fallbacks, timeouts, and api_base come from one place.

        Raises:
            LLMAnalysisError: If the provider call fails.
        """
        model = self.config.model_for(tier)
        try:
            return await self.client.chat.completions.create(
                model=model,
                response_model=response_model,
                messages=messages,
                max_retries=self.config.max_retries,
                timeout=self.config.request_timeout,
                fallbacks=self.config.fallback_models or None,
                api_base=self.config.api_base,
            )
        except Exception as e:
            logger.error(f"LLM structured call failed via {model}: {e}")
            raise LLMAnalysisError(
                f"LLM structured call failed via {model}: {e}",
                details={"model": model},
            ) from e

    async def _investigate(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        workspace: Workspace,
        max_rounds: int,
    ) -> List[Dict[str, Any]]:
        """Let the model gather evidence with read-only tools, bounded by
        max_rounds. Returns the extended transcript for the structured
        finish; tool failures are reported to the model, never raised."""
        for _ in range(max_rounds):
            response = await litellm.acompletion(
                model=model,
                messages=messages,
                tools=TOOL_DEFINITIONS,
                timeout=self.config.request_timeout,
            )
            message = response.choices[0].message
            tool_calls = getattr(message, "tool_calls", None)
            if not tool_calls:
                if getattr(message, "content", None):
                    messages.append({"role": "assistant", "content": message.content})
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": getattr(message, "content", None),
                    "tool_calls": [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.function.name,
                                "arguments": call.function.arguments,
                            },
                        }
                        for call in tool_calls
                    ],
                }
            )
            for call in tool_calls:
                try:
                    arguments = json.loads(call.function.arguments or "{}")
                except json.JSONDecodeError as e:
                    result = f"Invalid tool arguments: {e}"
                else:
                    result = execute_tool(workspace, call.function.name, arguments)
                messages.append(
                    {"role": "tool", "tool_call_id": call.id, "content": result}
                )
        return messages

    def _create_prompt(
        self,
        file_path: str,
        code_content: str,
        analysis_type: str,
        patch: Optional[str] = None,
        pr_context: Optional[Dict[str, str]] = None,
    ) -> str:
        """Build a diff-first review prompt.

        The diff is the review subject; the full file is context. Without a
        patch (new files, truncated diffs) we fall back to whole-file review.
        """
        intent = ""
        if pr_context and (pr_context.get("title") or pr_context.get("body")):
            body = (pr_context.get("body") or "").strip()[:2000]
            intent = (
                "**Pull request intent (review the change against this):**\n"
                f"Title: {pr_context.get('title', '')}\n"
                f"Description: {body or '(no description)'}\n\n"
            )

        if patch:
            subject = (
                f"**The change to review (unified diff for `{file_path}`):**\n"
                f"```diff\n{patch}\n```\n\n"
                "**Full file after the change (context only — do not review "
                f"unchanged code):**\n```python\n{code_content}\n```\n"
            )
            focus = (
                "1.  Review the change, not the file: only flag issues that the "
                "diff introduces or directly worsens. Line numbers MUST refer "
                "to the file version shown above (the new version).\n"
            )
        else:
            subject = f"**Code:**\n```python\n{code_content}\n```\n"
            focus = (
                "1.  Review this file for issues introduced by it being new or "
                "rewritten in this pull request.\n"
            )

        return f"""
        Analyze the following change from the file `{file_path}` for **{analysis_type.upper()}** issues.

        {intent}{subject}
        **Instructions:**
        {focus}2.  For each issue found, provide the line number, a clear description, a suggested fix, and a severity level.
        3.  The `type` must be one of: {", ".join([e.value for e in IssueType])}.
        4.  The `severity` must be one of: {", ".join([e.value for e in IssueSeverity])}.
        5.  Then question the change itself: what is the simplest version of this change that would work, and does the actual code do more than that (extra abstraction, indirection, configuration, or cleverness)? Complexity must be earned by the code, not excused by the reviewer. If the extra is not clearly justified, report it as a `maintainability` issue phrased as a question to the author (e.g. "Could this be a plain function — what does the class add?"). Conclude the change is fine only after genuinely arguing why it might not be.
        6.  Do not report style nitpicks a linter would catch, and do not report issues in unchanged code.
        7.  If no issues are found, return an empty list of issues.
        """


__all__ = ["LLMService"]
