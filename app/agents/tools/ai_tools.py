"""
AI-Powered Analysis Tools

This module defines the tools that the intelligent AI agent can use to
perform a deep, AI-driven analysis of code files.
"""

from typing import Dict, Any, List, Optional


from app.services.llm_service import LLMService
from app.services.workspace import Workspace
from app.utils.logger import logger


async def analyze_code_with_ai(
    llm_service: LLMService,
    file_path: str,
    code_content: str,
    patch: Optional[str] = None,
    pr_context: Optional[Dict[str, str]] = None,
    workspace: Optional[Workspace] = None,
    repo_context: Optional[Dict[str, Any]] = None,
    kb_hits: Optional[List[Dict[str, Any]]] = None,
    lens: Optional[str] = None,
    brief_context: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """
    A tool that uses an AI model to analyze a code file for various issues.

    Args:
        llm_service: An active instance of the LLMService.
        file_path: The path of the file to analyze.
        code_content: The actual content of the file.
        patch: Unified diff for this file in the PR, if available.
        pr_context: PR intent — {"title": ..., "body": ...}.
        workspace: Optional per-review checkout the model may investigate.
        repo_context: Optional KB convention profile for the repository.
        kb_hits: Optional retrieved KB context for this file.
        lens: Optional review lens for this pass (see app.agents.lenses).
        brief_context: Optional comprehension brief for this file —
            {"intent": ..., "file_note": ...}.

    Returns:
        A list of issues found by the AI model, validated against the required schema.
    """
    # A lens pass is that lens's analysis; without one, stay comprehensive.
    analysis_type = lens or "comprehensive"
    logger.info(f"Executing AI-powered {analysis_type} analysis for {file_path}")
    issues = await llm_service.analyze_code(
        file_path,
        code_content,
        analysis_type,
        patch=patch,
        pr_context=pr_context,
        workspace=workspace,
        repo_context=repo_context,
        kb_hits=kb_hits,
        lens=lens,
        brief_context=brief_context,
    )
    logger.info(
        f"AI analysis for {file_path} completed, found {len(issues)} issues."
    )
    return issues
