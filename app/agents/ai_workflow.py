"""
Intelligent AI-Driven Code Analysis Workflow

This module defines a sophisticated LangGraph workflow where an AI agent
makes  decisions about how to analyze a pull request.
"""

import asyncio
from typing import Any, Dict, List, Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.agents.lenses import LENSES
from app.agents.pipeline_models import (
    ConsistencyReview,
    DesignJudgment,
    ReviewBrief,
    SynthesisSummary,
    VerifiedIssue,
)
from app.agents.tools.ai_tools import analyze_code_with_ai
from app.agents.tools.workspace_tools import ToolContext
from app.config.settings import get_settings
from app.models.database import IssueSeverity, IssueType
from app.services.llm_service import AIAnalysisIssue, LLMService
from app.services.workspace import Workspace
from app.utils.logger import logger

# The comprehend stage sees every patch at once; cap the concatenation so a
# giant PR cannot blow the context window (largest files truncated first).
DIFF_DIGEST_CAP = 40_000

_TRUNCATION_MARKER = "\n... (truncated for length)"

# PR-level findings (design judgment questions) are attributed to this
# pseudo-file since they belong to the change-set, not any single file.
PR_PSEUDO_FILE = "__pr__"


class FileAnalysis(TypedDict):
    """Represents the analysis results for a single file."""

    file_path: str
    issues: List[Dict[str, Any]]


class AIAnalysisState(TypedDict):
    """
    Represents the state of the intelligent analysis workflow.
    """

    pr_data: Dict[str, Any]
    files_data: List[Dict[str, Any]]
    critical_files: List[str]
    analysis_results: List[FileAnalysis]
    final_summary: Dict[str, Any]
    llm_service: LLMService
    workspace: Optional[Workspace]
    repo_context: Optional[Dict[str, Any]]
    brief: Optional[ReviewBrief]
    pr_level_issues: List[Dict[str, Any]]
    existing_comments: List[Dict[str, Any]]


def build_diff_digest(
    files_data: List[Dict[str, Any]], cap: int = DIFF_DIGEST_CAP
) -> str:
    """Concatenate all patches into one digest, capped at ~`cap` chars.

    When over the cap, the largest patches are truncated first (with a
    visible marker) so small files always survive intact. Truncation is
    logged — never silent.
    """
    entries = [
        (f.get("filename", "unknown"), f.get("patch") or "(no patch available)")
        for f in files_data
    ]
    budgets = _fit_to_cap([len(patch) for _, patch in entries], cap)
    parts = []
    for (filename, patch), budget in zip(entries, budgets):
        if len(patch) > budget:
            logger.warning(
                f"Diff digest cap {cap}: truncating {filename} "
                f"from {len(patch)} to {budget} chars"
            )
            patch = patch[:budget] + _TRUNCATION_MARKER
        parts.append(f"--- {filename} ---\n{patch}")
    return "\n\n".join(parts)


def _fit_to_cap(sizes: List[int], cap: int) -> List[int]:
    """Per-entry budgets summing to <= cap; smaller entries keep full size,
    the remainder is split evenly among the larger ones."""
    budgets = [0] * len(sizes)
    remaining, left = cap, len(sizes)
    for index in sorted(range(len(sizes)), key=lambda i: sizes[i]):
        budgets[index] = min(sizes[index], remaining // max(left, 1))
        remaining -= budgets[index]
        left -= 1
    return budgets


def render_existing_comments_digest(
    existing_comments: List[Dict[str, Any]],
) -> str:
    """Render comments already on the PR as a do-not-re-report digest.

    Comments from other review tools (Sourcery, Copilot, ...) are framed
    as equally valid prior findings — a finding a bot already raised is
    just as much a duplicate as one a human raised. Returns "" when there
    is nothing on the PR yet.
    """
    if not existing_comments:
        return ""
    lines = []
    for comment in existing_comments:
        path = comment.get("path")
        location = f"{path} line {comment.get('line')}" if path else "PR-level"
        author = comment.get("author") or "unknown"
        lines.append(f"- [{location}] {author}: {comment.get('body', '')}")
    return (
        "**Already raised on this PR — do not re-report:**\n"
        "Comments below come from humans and from other review tools; "
        "treat them all as equally valid prior findings.\n"
        + "\n".join(lines)
    )


def compute_quality_score(
    severity_breakdown: Dict[str, int], total_files: int
) -> float:
    """0-100 score: weighted issue penalty averaged over analyzed files."""
    weights = {"critical": 25.0, "high": 10.0, "medium": 4.0, "low": 1.0}
    penalty = sum(
        weights.get(severity, 1.0) * count
        for severity, count in severity_breakdown.items()
    )
    return round(max(0.0, 100.0 - penalty / max(total_files, 1)), 1)


class AIWorkflow:
    """
    Orchestrates an AI agent's decision-making process for code review.
    """

    def __init__(self):
        self.graph = self._build_graph()
        logger.info("AI Agent analysis workflow initialized")

    def _build_graph(self) -> StateGraph:
        """
        Builds the LangGraph workflow for the AI agent.
        """
        workflow = StateGraph(AIAnalysisState)

        # Add nodes
        workflow.add_node("comprehend", self.comprehend_node)
        workflow.add_node("triage_pr", self.triage_pr_node)
        workflow.add_node("design_judgment", self.design_judgment_node)
        workflow.add_node("analyze_files", self.analyze_files_node)
        workflow.add_node("consistency", self.consistency_node)
        workflow.add_node("verify", self.verify_node)
        workflow.add_node("synthesize_report", self.synthesize_report_node)

        # Define the flow
        workflow.set_entry_point("comprehend")
        workflow.add_edge("comprehend", "triage_pr")
        workflow.add_edge("triage_pr", "design_judgment")
        workflow.add_edge("design_judgment", "analyze_files")
        workflow.add_edge("analyze_files", "consistency")
        workflow.add_edge("consistency", "verify")
        workflow.add_edge("verify", "synthesize_report")
        workflow.add_edge("synthesize_report", END)

        return workflow.compile()

    async def run(
        self,
        pr_data: Dict[str, Any],
        files_data: List[Dict[str, Any]],
        workspace: Optional[Workspace] = None,
        repo_context: Optional[Dict[str, Any]] = None,
        existing_comments: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Run the intelligent analysis workflow.
        """
        llm_service = LLMService()

        initial_state: AIAnalysisState = {
            "pr_data": pr_data,
            "files_data": files_data,
            "critical_files": [],
            "analysis_results": [],
            "final_summary": {},
            "llm_service": llm_service,
            "workspace": workspace,
            "repo_context": repo_context,
            "brief": None,
            "pr_level_issues": [],
            "existing_comments": existing_comments or [],
        }
        final_state = await self.graph.ainvoke(initial_state)
        return self._format_output(final_state)

    async def comprehend_node(self, state: AIAnalysisState) -> AIAnalysisState:
        """Build a ReviewBrief from the PR intent plus the full diff.

        Runs before triage so every later stage can reason about the whole
        change-set. A provider failure here fails the run — reviewing
        without comprehension would silently degrade every stage after it.
        """
        pr_data = state["pr_data"]
        digest = build_diff_digest(state["files_data"])
        body = (pr_data.get("body") or "").strip()[:2000]
        prompt = (
            "Read this pull request and produce a review brief for the "
            "reviewers who will examine each file.\n\n"
            f"Title: {pr_data.get('title', '')}\n"
            f"Description: {body or '(no description)'}\n\n"
            "**All changes (unified diffs, largest files may be truncated):**\n"
            f"{digest}\n\n"
            "Describe the PR's intent, summarize the change-set, note per "
            "file what changed and why it matters, and call out risk areas "
            "and cross-file concerns. Be terse: at most two sentences per "
            "file note, at most eight risk areas — the brief must stay far "
            "smaller than the diff it describes."
        )
        messages = [
            {
                "role": "system",
                "content": state["llm_service"]._system_prompt("comprehend"),
            },
            {"role": "user", "content": prompt},
        ]
        brief = await state["llm_service"].structured(
            messages, ReviewBrief, tier="comprehend"
        )
        state["brief"] = brief
        logger.info(
            f"Comprehend stage produced a brief covering "
            f"{len(brief.file_notes)} files."
        )
        return state

    async def triage_pr_node(self, state: AIAnalysisState) -> AIAnalysisState:
        """
        AI agent examines the PR to identify critical files for review.
        """
        # This is where the AI would decide which files to prioritize.
        # For now, we'll select all Python files.
        state["critical_files"] = [
            f["filename"]
            for f in state["files_data"]
            if f.get("filename", "").endswith(".py")
        ]
        logger.info(
            f"AI triage identified {len(state['critical_files'])} critical files."
        )
        return state

    async def design_judgment_node(self, state: AIAnalysisState) -> AIAnalysisState:
        """Judge the whole change-set's design against an independent
        expectation formed FIRST from the intent alone.

        Flagged questions become `is_question` issues attributed to the
        `__pr__` pseudo-file (carried in `pr_level_issues`). A provider
        failure fails the run; tool failures already degrade inside the
        investigation loop.
        """
        llm_service = state["llm_service"]
        prompt = self._design_judgment_prompt(state)
        workspace = state.get("workspace")
        system_content = llm_service._system_prompt(
            "judgment",
            state.get("repo_context"),
            has_tools=workspace is not None,
        )
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": prompt},
        ]

        if workspace is not None:
            max_rounds = get_settings().agent.max_tool_rounds
            model = llm_service.config.model_for("judgment")
            messages = await llm_service._investigate(
                messages, model, ToolContext(workspace=workspace), max_rounds
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Investigation complete. Now produce your final "
                        "judgment as the structured result."
                    ),
                }
            )

        judgment: DesignJudgment = await llm_service.structured(
            messages, DesignJudgment, tier="judgment"
        )

        if judgment.should_flag:
            state["pr_level_issues"] = [
                AIAnalysisIssue(
                    type=IssueType.MAINTAINABILITY,
                    severity=IssueSeverity.LOW,
                    line=0,
                    description=question,
                    suggestion=(
                        "Consider the simpler alternative: "
                        f"{judgment.simplest_alternative}"
                    ),
                    is_question=True,
                ).model_dump()
                for question in judgment.questions
            ]
        else:
            state["pr_level_issues"] = []
        logger.info(
            f"Design judgment: {judgment.complexity_verdict}, "
            f"{len(state['pr_level_issues'])} question(s) raised for "
            f"{PR_PSEUDO_FILE}."
        )
        return state

    def _design_judgment_prompt(self, state: AIAnalysisState) -> str:
        """Expectation-first prompt: simplest design, then the actual set."""
        brief = state.get("brief")
        pr_data = state["pr_data"]
        intent = brief.intent if brief else pr_data.get("title", "")
        brief_block = ""
        if brief:
            risks = ", ".join(brief.risk_areas) or "(none noted)"
            concerns = ", ".join(brief.cross_file_concerns) or "(none noted)"
            brief_block = (
                f"Change summary: {brief.change_summary}\n"
                f"Risk areas: {risks}\n"
                f"Cross-file concerns: {concerns}\n"
            )
        file_lines = "\n".join(
            f"- {f.get('filename', 'unknown')} "
            f"({len(f.get('patch') or '')} patch chars)"
            for f in state["files_data"]
        )
        return (
            "Step 1 — independent expectation. Before considering the "
            "actual code, describe the simplest design that satisfies "
            "this intent:\n"
            f"Intent: {intent}\n\n"
            "Step 2 — compare that expectation to the actual change-set "
            "below. Anything the code does beyond the simplest design "
            "must justify itself; when it does not, raise a question to "
            "the author. Conclude the design is proportional only after "
            "genuinely arguing why it might not be.\n\n"
            f"{brief_block}"
            "Files changed (with patch sizes):\n"
            f"{file_lines}\n"
        )

    async def analyze_files_node(
        self,
        state: AIAnalysisState,
        max_concurrency: Optional[int] = None,
        lenses: Optional[List[str]] = None,
    ) -> AIAnalysisState:
        """Fan out files × configured lenses concurrently under one semaphore.

        Every (file, lens) pair is one bounded analysis unit; per-file
        issues are merged across lenses afterwards (overlap is handled by
        the consistency stage, not here). One unit's LLMAnalysisError fails
        the whole run (asyncio.gather propagates the first exception) —
        loud beats a silently partial review.
        """
        if max_concurrency is None:
            max_concurrency = get_settings().agent.max_concurrent_analyses
        if lenses is None:
            lenses = get_settings().agent.lenses
        unknown = [name for name in lenses if name not in LENSES]
        if unknown:
            raise ValueError(
                f"Unknown review lenses configured: {unknown}; "
                f"valid lenses: {sorted(LENSES)}"
            )
        semaphore = asyncio.Semaphore(max_concurrency)
        files_by_path = {f.get("filename"): f for f in state["files_data"]}
        llm_service = state["llm_service"]
        workspace = state.get("workspace")
        repo_context = state.get("repo_context")
        brief = state.get("brief")
        pr_context = {
            "title": state["pr_data"].get("title", ""),
            "body": state["pr_data"].get("body", ""),
        }

        async def analyze_unit(
            file_path: str, file_data: Dict[str, Any], lens: str
        ) -> List[Dict[str, Any]]:
            brief_context = None
            if brief is not None:
                brief_context = {
                    "intent": brief.intent,
                    "file_note": brief.file_notes.get(file_path, ""),
                }
            async with semaphore:
                logger.info(f"AI is analyzing {file_path} through the {lens} lens")
                return await analyze_code_with_ai(
                    llm_service,
                    file_path,
                    file_data["content"],
                    patch=file_data.get("patch"),
                    pr_context=pr_context,
                    workspace=workspace,
                    repo_context=repo_context,
                    kb_hits=file_data.get("kb_hits"),
                    lens=lens,
                    brief_context=brief_context,
                )

        units: List[tuple] = []
        for file_path in state["critical_files"]:
            file_data = files_by_path.get(file_path)
            if not file_data or not file_data.get("content"):
                logger.warning(f"No content for {file_path}, skipping analysis.")
                continue
            for lens in lenses:
                units.append((file_path, analyze_unit(file_path, file_data, lens)))

        logger.info(
            f"Lens fan-out: {len(units)} analysis units "
            f"({len({path for path, _ in units})} files × {len(lenses)} lenses)"
        )
        unit_results = await asyncio.gather(*(coro for _, coro in units))

        merged: Dict[str, List[Dict[str, Any]]] = {}
        for (file_path, _), issues in zip(units, unit_results):
            merged.setdefault(file_path, []).extend(issues)
        state["analysis_results"] = [
            {"file_path": path, "issues": issues}
            for path, issues in merged.items()
        ]
        return state

    async def consistency_node(self, state: AIAnalysisState) -> AIAnalysisState:
        """One whole-change-set pass: cross-file drift the per-file lenses
        cannot see (signature↔caller, changed-X-forgot-Y) plus deduplication
        of the same problem reported by two lenses.

        A provider failure fails the run; out-of-range duplicate indexes
        from the model are logged and ignored, never applied blindly.
        """
        llm_service = state["llm_service"]
        candidates: List[tuple] = [
            (PR_PSEUDO_FILE, issue) for issue in state["pr_level_issues"]
        ]
        for result in state["analysis_results"]:
            candidates.extend(
                (result["file_path"], issue) for issue in result["issues"]
            )

        digest = build_diff_digest(state["files_data"])
        candidate_lines = "\n".join(
            f"[{index}] {path} line {issue.get('line', 0)} "
            f"({issue.get('severity', 'low')} {issue.get('type', '')}): "
            f"{issue.get('description', '')}"
            for index, (path, issue) in enumerate(candidates)
        )
        prompt = (
            "Review this change-set as a whole.\n\n"
            "**All changes (unified diffs, largest files may be truncated):**\n"
            f"{digest}\n\n"
            "**Candidate issues found so far (numbered):**\n"
            f"{candidate_lines or '(no candidate issues)'}\n\n"
            "1. Report additional cross-file issues the per-file passes "
            "missed: signature changes whose callers were not updated, "
            "changed-X-forgot-Y drift, the same concern handled "
            "inconsistently across files.\n"
            "2. List the indexes of candidate issues that report the same "
            "underlying problem as another candidate — keep the "
            "best-phrased one and list only the redundant duplicates."
        )
        messages: List[Dict[str, Any]] = [
            {
                "role": "system",
                "content": llm_service._system_prompt("consistency"),
            },
            {"role": "user", "content": prompt},
        ]
        review: ConsistencyReview = await llm_service.structured(
            messages, ConsistencyReview, tier="consistency"
        )

        drops = set()
        for index in review.duplicate_indexes:
            if 0 <= index < len(candidates):
                path, issue = candidates[index]
                logger.info(
                    f"Consistency dropped duplicate [{index}] in {path}: "
                    f"{issue.get('description', '')}"
                )
                drops.add(index)
            else:
                logger.warning(
                    f"Consistency returned out-of-range duplicate index "
                    f"{index} (of {len(candidates)} candidates); ignoring."
                )

        kept = [
            (path, issue)
            for index, (path, issue) in enumerate(candidates)
            if index not in drops
        ]
        state["pr_level_issues"] = [
            issue for path, issue in kept if path == PR_PSEUDO_FILE
        ]
        per_file: Dict[str, List[Dict[str, Any]]] = {
            result["file_path"]: [] for result in state["analysis_results"]
        }
        for path, issue in kept:
            if path != PR_PSEUDO_FILE:
                per_file[path].append(issue)
        for cross in review.cross_file_issues:
            data = cross.model_dump()
            path = data.pop("file_path")
            per_file.setdefault(path, []).append(data)
        state["analysis_results"] = [
            {"file_path": path, "issues": issues}
            for path, issues in per_file.items()
        ]
        logger.info(
            f"Consistency pass dropped {len(drops)} duplicate(s) and added "
            f"{len(review.cross_file_issues)} cross-file issue(s)."
        )
        return state

    # Only these severities are worth an adversarial verification call;
    # questions and low-severity findings skip it (cost control).
    _VERIFY_SEVERITIES = ("medium", "high", "critical")

    async def verify_node(
        self, state: AIAnalysisState, max_concurrency: Optional[int] = None
    ) -> AIAnalysisState:
        """Adversarially verify every non-question issue of medium+ severity.

        Each finding gets one structured call told to REFUTE it against the
        actual code (tools enabled when a workspace exists, defaulting to
        refuted when evidence is missing). Refuted issues are dropped with
        the model's reason logged; survivors get `verified=True` and the
        verdict's confidence. When comments already exist on the PR, the
        verdict also judges the finding against them: a genuine finding an
        existing comment covers survives with `should_report=False` and a
        `skip_reason` instead of being posted again. Bounded by the same
        semaphore as analysis; a provider failure fails the run.
        """
        if max_concurrency is None:
            max_concurrency = get_settings().agent.max_concurrent_analyses
        semaphore = asyncio.Semaphore(max_concurrency)
        llm_service = state["llm_service"]
        workspace = state.get("workspace")
        files_by_path = {f.get("filename"): f for f in state["files_data"]}
        system_content = llm_service._system_prompt(
            "verify", has_tools=workspace is not None
        )
        comments_digest = render_existing_comments_digest(
            state.get("existing_comments") or []
        )

        def needs_verification(issue: Dict[str, Any]) -> bool:
            return (
                not issue.get("is_question")
                and issue.get("severity", "low") in self._VERIFY_SEVERITIES
            )

        async def verify_one(
            file_path: str, issue: Dict[str, Any]
        ) -> Optional[Dict[str, Any]]:
            patch = (files_by_path.get(file_path) or {}).get("patch") or (
                "(no patch available)"
            )
            prompt = (
                "A reviewer reported this finding:\n"
                f"File: {file_path}\n"
                f"Line: {issue.get('line', 0)}\n"
                f"Severity: {issue.get('severity', '')}, "
                f"type: {issue.get('type', '')}\n"
                f"Finding: {issue.get('description', '')}\n"
                f"Suggested fix: {issue.get('suggestion', '')}\n\n"
                f"**The change (unified diff for `{file_path}`):**\n"
                f"```diff\n{patch}\n```\n\n"
                "Try to REFUTE this finding against the actual code. "
                "Default to refuted when evidence is missing."
            )
            if comments_digest:
                prompt += (
                    f"\n\n{comments_digest}\n\n"
                    "If the finding holds but one of the comments above "
                    "already raises the same point, do NOT refute it — "
                    "instead set should_report=false with skip_reason "
                    "'duplicate'."
                )
            messages: List[Dict[str, Any]] = [
                {"role": "system", "content": system_content},
                {"role": "user", "content": prompt},
            ]
            async with semaphore:
                if workspace is not None:
                    max_rounds = get_settings().agent.max_tool_rounds
                    model = llm_service.config.model_for("verify")
                    messages = await llm_service._investigate(
                        messages, model, ToolContext(workspace=workspace), max_rounds
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Investigation complete. Now produce your "
                                "final verdict as the structured result."
                            ),
                        }
                    )
                verdict: VerifiedIssue = await llm_service.structured(
                    messages, VerifiedIssue, tier="verify"
                )
            if verdict.refuted:
                logger.info(
                    f"Verify refuted {file_path} line {issue.get('line', 0)} "
                    f"({issue.get('description', '')!r}): {verdict.reason}"
                )
                return None
            if not verdict.should_report:
                logger.info(
                    f"Verify marked {file_path} line {issue.get('line', 0)} "
                    f"as not reportable ({verdict.skip_reason}): "
                    f"{verdict.reason}"
                )
            return {
                **issue,
                "verified": True,
                "confidence": verdict.confidence,
                "should_report": verdict.should_report,
                "skip_reason": verdict.skip_reason,
            }

        tasks = []  # (result_index, issue_index, coroutine)
        for result_index, result in enumerate(state["analysis_results"]):
            for issue_index, issue in enumerate(result["issues"]):
                if needs_verification(issue):
                    tasks.append(
                        (
                            result_index,
                            issue_index,
                            verify_one(result["file_path"], issue),
                        )
                    )
        logger.info(f"Adversarial verify: {len(tasks)} finding(s) to check.")
        verdicts = await asyncio.gather(*(coro for _, _, coro in tasks))

        replacements = {
            (result_index, issue_index): verdict
            for (result_index, issue_index, _), verdict in zip(tasks, verdicts)
        }
        for result_index, result in enumerate(state["analysis_results"]):
            result["issues"] = [
                replacements.get((result_index, issue_index), issue)
                for issue_index, issue in enumerate(result["issues"])
                if replacements.get((result_index, issue_index), issue) is not None
            ]
        return state

    # The synthesis writer sees at most this many findings — the vital few,
    # highest severity first; anything beyond is noise for a summary.
    _SYNTHESIS_FINDINGS_CAP = 30

    async def synthesize_report_node(self, state: AIAnalysisState) -> AIAnalysisState:
        """Deterministic aggregation plus one LLM-written overall summary.

        Questions to the author (`is_question`, including PR-level ones)
        are surfaced separately in `questions_to_author` and never counted
        in breakdowns or the quality score. Defects count when verified,
        or when low severity (below the verification threshold); an
        unverified medium+ issue that slipped past verify is excluded. A
        provider failure writing the summary fails the run.
        """
        logger.info("AI is synthesizing the final report.")
        analysis_results = state["analysis_results"]
        total_files = len(analysis_results)

        located = [
            (PR_PSEUDO_FILE, issue) for issue in state["pr_level_issues"]
        ] + [
            (result["file_path"], issue)
            for result in analysis_results
            for issue in result.get("issues", [])
        ]
        questions = [
            {**issue, "file_path": path}
            for path, issue in located
            if issue.get("is_question")
        ]
        counted = [
            (path, issue)
            for path, issue in located
            if not issue.get("is_question")
            and (
                issue.get("verified")
                or issue.get("severity", "low") not in self._VERIFY_SEVERITIES
            )
        ]

        severity_breakdown = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        type_breakdown: Dict[str, int] = {}
        for _, issue in counted:
            severity = issue.get("severity", "low")
            issue_type = issue.get("type", "style")
            if severity in severity_breakdown:
                severity_breakdown[severity] += 1
            type_breakdown[issue_type] = type_breakdown.get(issue_type, 0) + 1

        overall_summary = await self._write_overall_summary(
            state, counted, len(questions)
        )

        summary = {
            "total_files_analyzed": total_files,
            "total_issues": len(counted),
            "severity_breakdown": severity_breakdown,
            "issue_type_breakdown": type_breakdown,
            "code_quality_score": compute_quality_score(
                severity_breakdown, total_files
            ),
            "questions_to_author": questions,
            "overall_summary": overall_summary,
        }

        state["final_summary"] = summary
        logger.info(
            f"AI has synthesized the final report: {len(counted)} issue(s), "
            f"{len(questions)} question(s) to the author."
        )
        return state

    async def _write_overall_summary(
        self,
        state: AIAnalysisState,
        counted: List[tuple],
        question_count: int,
    ) -> str:
        """One structured call (tier `synthesize`) writing the closing prose:
        the brief plus the surviving findings, highest severity first."""
        severity_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        ordered = sorted(
            counted,
            key=lambda item: severity_rank.get(item[1].get("severity", "low"), 4),
        )
        if len(ordered) > self._SYNTHESIS_FINDINGS_CAP:
            logger.warning(
                f"Synthesis findings cap {self._SYNTHESIS_FINDINGS_CAP}: "
                f"summarizing only the top of {len(ordered)} findings."
            )
            ordered = ordered[: self._SYNTHESIS_FINDINGS_CAP]
        finding_lines = "\n".join(
            f"- {path} line {issue.get('line', 0)} "
            f"({issue.get('severity', 'low')} {issue.get('type', '')}): "
            f"{issue.get('description', '')}"
            for path, issue in ordered
        )

        brief = state.get("brief")
        brief_block = ""
        if brief is not None:
            brief_block = (
                f"PR intent: {brief.intent}\n"
                f"Change summary: {brief.change_summary}\n\n"
            )
        comments_digest = render_existing_comments_digest(
            state.get("existing_comments") or []
        )
        comments_block = ""
        if comments_digest:
            comments_block = (
                f"{comments_digest}\n"
                "Do not restate points those comments already make.\n\n"
            )
        prompt = (
            "Write the overall summary for this code review.\n\n"
            f"{brief_block}"
            f"{comments_block}"
            "**Surviving findings (highest severity first):**\n"
            f"{finding_lines or '(no findings survived review)'}\n\n"
            f"There are also {question_count} question(s) to the author, "
            "reported separately — do not restate them.\n\n"
            "Summarize the vital few findings, prioritized, in plain "
            "language for the author. A clean review deserves saying so "
            "plainly."
        )
        llm_service = state["llm_service"]
        messages: List[Dict[str, Any]] = [
            {
                "role": "system",
                "content": llm_service._system_prompt("synthesize"),
            },
            {"role": "user", "content": prompt},
        ]
        result: SynthesisSummary = await llm_service.structured(
            messages, SynthesisSummary, tier="synthesize"
        )
        return result.overall_summary

    def _format_output(self, final_state: AIAnalysisState) -> Dict[str, Any]:
        """
        Formats the final state into the required output structure for database saving.
        """
        files_by_path = {
            f.get("filename"): f for f in final_state.get("files_data", [])
        }

        formatted_files = {}
        for file_analysis in final_state.get("analysis_results", []):
            file_path = file_analysis["file_path"]
            source = files_by_path.get(file_path, {})
            content = source.get("content") or ""
            formatted_files[file_path] = {
                "language": source.get("language") or "unknown",
                "size": len(content.encode("utf-8")),
                "issues": file_analysis["issues"],
            }

        return {
            "summary": final_state.get("final_summary", {}),
            "files": formatted_files,
        }
