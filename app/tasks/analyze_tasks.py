"""
Celery Tasks for Code Analysis

Contains async tasks for processing GitHub PR analysis with real GitHub integration.
"""

import asyncio
from datetime import datetime
from typing import Dict, Any, List, Optional
from uuid import UUID
import os

from app.tasks.celery_app import celery
from app.services.comment_filter import (
    build_inline_comments,
    build_summary_body,
    filter_postable,
)
from app.services.github import GitHubService
from app.services.kb.embeddings import embed_texts
from app.services.kb.profile import generate_profile
from app.services.kb.search import build_file_query, kb_search
from app.services.kb.store import KBStore
from app.services.llm_service import LLMService
from app.services.workspace import WorkspaceManager
from app.utils.language_detection import LanguageDetector
from app.config.database import get_database_manager
from app.config.settings import get_settings
from app.agents.analyzer import LangGraphAnalyzer
from app.models.database import (
    AnalysisTask,
    AnalysisResult,
    AnalysisSummary,
    TaskStatus,
)
from app.utils.logger import logger
from app.utils.exceptions import (
    GitHubAPIException,
    InvalidRepositoryException,
    RateLimitExceededException,
    WorkspaceError,
)


_worker_loop: Optional[asyncio.AbstractEventLoop] = None


def run_async_in_celery(coro):
    """
    Run a coroutine on a persistent event loop owned by the worker process.

    Reusing a single loop keeps asyncpg connections bound to one loop across the
    many async calls in a task, avoiding cross-loop errors in Celery's prefork
    workers (where each child executes one task at a time).
    """
    global _worker_loop
    if _worker_loop is None or _worker_loop.is_closed():
        _worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_worker_loop)
    return _worker_loop.run_until_complete(coro)


async def update_task_status(
    task_id: UUID, status: TaskStatus, progress: float, message: str = None
) -> None:
    """
    Update task status in database using proper async SQLModel operations.

    Args:
        task_id: Task UUID
        status: New task status
        progress: Progress percentage
        message: Optional status message
    """
    try:
        db_manager = get_database_manager()
        if not db_manager._initialized:
            db_manager.initialize()

        async with db_manager.get_session() as session:
            task = await session.get(AnalysisTask, task_id)
            if task:
                task.status = status
                task.progress = progress

                # Handle datetime fields properly (using naive datetimes)
                now = datetime.now()  # This creates a naive datetime

                if status == TaskStatus.PROCESSING and not task.started_at:
                    task.started_at = now
                elif status in [TaskStatus.COMPLETED, TaskStatus.FAILED]:
                    task.completed_at = now

                if message:
                    task.error_message = (
                        message if status == TaskStatus.FAILED else None
                    )

                await session.commit()
                logger.debug(f"Updated task {task_id} status to {status}")
            else:
                logger.warning(f"Task {task_id} not found for status update")

    except Exception as e:
        logger.error(f"Failed to update task status: {e}")


async def save_analysis_results(
    task_id: UUID, analysis_results: Dict[str, Any], pr_metadata: Dict[str, Any]
) -> None:
    """
    Save analysis results to database using proper async SQLModel operations.

    Args:
        task_id: Task UUID
        analysis_results: Analysis results data
        pr_metadata: Pull request metadata
    """
    try:
        db_manager = get_database_manager()
        if not db_manager._initialized:
            db_manager.initialize()

        async with db_manager.get_session() as session:
            # Create analysis results for each file
            for file_path, file_analysis in analysis_results.get("files", {}).items():
                file_name = os.path.basename(file_path)

                analysis_result = AnalysisResult(
                    task_id=task_id,
                    file_name=file_name,
                    file_path=file_path,
                    file_size=file_analysis.get("size", 0),
                    language=file_analysis.get("language", "unknown"),
                    issues=file_analysis.get("issues", []),
                )
                session.add(analysis_result)

            # Create task summary with fallbacks from breakdowns
            summary_in = analysis_results.get("summary", {}) or {}
            sev = summary_in.get("severity_breakdown", {}) or {}
            typ = summary_in.get("issue_type_breakdown", {}) or {}

            summary = AnalysisSummary(
                task_id=task_id,
                total_files=summary_in.get(
                    "total_files", summary_in.get("total_files_analyzed", 0)
                ),
                total_issues=summary_in.get("total_issues", 0),
                critical_issues=summary_in.get(
                    "critical_issues", sev.get("critical", 0)
                ),
                high_issues=summary_in.get("high_issues", sev.get("high", 0)),
                medium_issues=summary_in.get("medium_issues", sev.get("medium", 0)),
                low_issues=summary_in.get("low_issues", sev.get("low", 0)),
                style_issues=summary_in.get("style_issues", typ.get("style", 0)),
                bug_issues=summary_in.get("bug_issues", typ.get("bug", 0)),
                performance_issues=summary_in.get(
                    "performance_issues", typ.get("performance", 0)
                ),
                security_issues=summary_in.get(
                    "security_issues", typ.get("security", 0)
                ),
                maintainability_issues=summary_in.get(
                    "maintainability_issues", typ.get("maintainability", 0)
                ),
                best_practice_issues=summary_in.get(
                    "best_practice_issues", typ.get("best_practice", 0)
                ),
                code_quality_score=summary_in.get(
                    "code_quality_score", summary_in.get("overall_score", 0.0)
                ),
                maintainability_score=summary_in.get("maintainability_score", 0.0),
            )
            session.add(summary)

            await session.commit()
            logger.info(f"Saved analysis results for task {task_id}")

    except Exception as e:
        logger.error(f"Failed to save analysis results: {e}")
        raise


async def prepare_kb_context(
    files_for_analysis: List[Dict[str, Any]],
    repo_url: str,
    root_dir: str,
    head_sha: str,
) -> Optional[Dict[str, Any]]:
    """Index the repo into the KB, ensure a convention profile, and attach
    per-file kb_hits to files_for_analysis.

    Returns the profile dict (or None). Every stage degrades independently
    with a warning — a KB failure never fails the review.
    """
    settings = get_settings()
    if not settings.kb.enabled:
        return None

    try:
        store = KBStore()
        kb_repo = await store.ensure_indexed(
            repo_url, root_dir, head_sha, settings.kb
        )
        if kb_repo is None:
            return None
    except Exception as e:
        logger.warning(f"KB indexing unavailable, reviewing without KB: {e}")
        return None

    profile = None
    try:
        profile = await store.get_profile(repo_url)
        if profile is None:
            profile = await generate_profile(
                LLMService(), root_dir, settings.kb.profile_sample_files
            )
            await store.save_profile(repo_url, profile)
    except Exception as e:
        logger.warning(f"KB profile unavailable, continuing without it: {e}")
        profile = None

    try:
        db_manager = get_database_manager()
        if not db_manager._initialized:
            db_manager.initialize()
        async with db_manager.get_session() as session:
            for file_data in files_for_analysis:
                query = build_file_query(
                    file_data.get("filename", ""), file_data.get("patch")
                )
                query_embedding = None
                if settings.kb.embedding_model:
                    vectors = await embed_texts(
                        [query],
                        settings.kb.embedding_model,
                        settings.kb.embedding_dim,
                    )
                    query_embedding = vectors[0] if vectors else None
                file_data["kb_hits"] = await kb_search(
                    session,
                    kb_repo.id,
                    query,
                    k=settings.kb.search_top_k,
                    query_embedding=query_embedding,
                )
    except Exception as e:
        logger.warning(
            f"KB search unavailable, continuing without retrieved context: {e}"
        )

    return profile


def fetch_existing_comments(
    github_service: GitHubService, repo_url: str, pr_number: int
) -> List[Dict[str, Any]]:
    """Best-effort fetch of comments already on the PR.

    A failure here means reviewing without duplicate awareness — a warning,
    never a failed review.
    """
    try:
        return github_service.get_existing_review_comments(repo_url, pr_number)
    except Exception as e:
        logger.warning(
            f"Could not fetch existing comments for PR #{pr_number}, "
            f"reviewing without duplicate awareness: {e}"
        )
        return []


def flatten_issues(analysis_results: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Flatten per-file analysis results into findings carrying file_path."""
    return [
        {**issue, "file_path": file_path}
        for file_path, file_analysis in analysis_results.get("files", {}).items()
        for issue in file_analysis.get("issues", [])
    ]


def maybe_post_review(
    github_service: GitHubService,
    repo_url: str,
    pr_number: int,
    analysis_results: Dict[str, Any],
    files_for_analysis: List[Dict[str, Any]],
    existing_comments: List[Dict[str, Any]],
    post_comments: bool,
) -> None:
    """Post the verified findings back to the PR as one review, when
    allowed.

    Posting is opt-in twice over: the `[github] post_comments` config
    switch AND the request's `post_comments` flag must both be true.
    Findings pass the deterministic duplicate guard first; patch-invalid
    positions fold into the summary body. When nothing new survives the
    guard, no review is posted at all (re-running a review must add zero
    comments). Fail-open: a posting failure is logged, never raised — the
    analysis results are already saved.
    """
    settings = get_settings()
    if not (settings.github.post_comments and post_comments):
        logger.info(
            "Review posting disabled (config switch and request flag must "
            "both allow it); analysis results saved only."
        )
        return

    try:
        issues = flatten_issues(analysis_results)
        postable, skipped = filter_postable(issues, existing_comments)
        patches = {
            f.get("filename"): f.get("patch") for f in files_for_analysis
        }
        inline, overflow = build_inline_comments(postable, patches)
        if not inline and not overflow:
            logger.info(
                f"No new findings to post on PR #{pr_number} "
                f"({len(skipped)} skipped by the duplicate guard); "
                "not posting a review."
            )
            return
        summary_md = build_summary_body(
            analysis_results.get("summary", {}), overflow, len(inline)
        )
        github_service.post_review(repo_url, pr_number, summary_md, inline)
        logger.info(
            f"Posted review on PR #{pr_number}: {len(inline)} inline "
            f"comment(s), {len(overflow)} folded into the summary, "
            f"{len(skipped)} skipped."
        )
    except Exception as e:
        logger.error(
            f"Failed to post review comments on PR #{pr_number} "
            f"(analysis results are saved regardless): {e}"
        )


@celery.task(bind=True)
def analyze_pr_task(
    self,
    task_id: str,
    repo_url: str,
    pr_number: int,
    github_token: str = None,
    post_comments: bool = False,
):
    """
    Analyze a GitHub Pull Request asynchronously.

    Args:
        task_id: Database task ID (UUID as string)
        repo_url: GitHub repository URL
        pr_number: Pull request number
        github_token: Optional GitHub token for private repos
        post_comments: Post findings back to the PR as a review (also
            requires the [github] post_comments config switch)

    Returns:
        dict: Analysis results
    """
    task_uuid = UUID(task_id)

    try:
        logger.info(f"Starting analysis for PR #{pr_number} from {repo_url}")

        # Update task status to processing
        run_async_in_celery(
            update_task_status(
                task_uuid, TaskStatus.PROCESSING, 0.0, "Starting analysis..."
            )
        )

        # Initialize services
        github_service = GitHubService(github_token)
        language_detector = LanguageDetector()
        # Initialize LangGraph analyzer
        langgraph_analyzer = LangGraphAnalyzer()

        # Fetch PR metadata
        self.update_state(
            state="PROGRESS",
            meta={
                "current": 10,
                "total": 100,
                "status": "Fetching PR metadata...",
                "task_id": task_id,
            },
        )

        pr_metadata = github_service.get_pull_request_metadata(repo_url, pr_number)
        run_async_in_celery(
            update_task_status(
                task_uuid, TaskStatus.PROCESSING, 10.0, "PR metadata fetched"
            )
        )

        logger.info(f"Fetched metadata for PR: '{pr_metadata['title']}'")

        # Check if PR is analyzable
        if pr_metadata["state"] not in ["open", "closed"]:
            run_async_in_celery(
                update_task_status(
                    task_uuid,
                    TaskStatus.FAILED,
                    0.0,
                    f"PR is in '{pr_metadata['state']}' state",
                )
            )
            return {"error": f"PR is in '{pr_metadata['state']}' state"}

        # Fetch PR files
        self.update_state(
            state="PROGRESS",
            meta={
                "current": 30,
                "total": 100,
                "status": "Fetching changed files...",
                "task_id": task_id,
            },
        )

        pr_files_data = github_service.get_pull_request_files(repo_url, pr_number)
        files = pr_files_data["files"]
        file_count = len(files)

        run_async_in_celery(
            update_task_status(
                task_uuid,
                TaskStatus.PROCESSING,
                30.0,
                f"Found {file_count} files to analyze",
            )
        )

        logger.info(f"Found {file_count} files to analyze")

        # Comments already on the PR (humans and other tools) feed the
        # duplicate-awareness layers; fetched best-effort.
        existing_comments = fetch_existing_comments(
            github_service, repo_url, pr_number
        )

        if file_count == 0:
            run_async_in_celery(
                update_task_status(
                    task_uuid, TaskStatus.COMPLETED, 100.0, "No files to analyze"
                )
            )
            return {"message": "No files to analyze", "files": []}

        # File content lives on the PR's head repository (a fork for cross-repo PRs)
        content_repo_url = f"https://github.com/{pr_metadata['head']['repo']}"
        head_sha = pr_metadata["head"]["sha"]

        # Collect file contents for AI analysis
        files_for_analysis = []
        analyzed_count = 0

        logger.info(f"Processing {file_count} files for analysis")

        for i, file_info in enumerate(files):
            file_path = file_info["filename"]

            logger.debug(f"Processing file {i + 1}/{file_count}: {file_path}")

            # Update progress
            progress = 30 + (i / file_count) * 50  # 30-80% for file collection
            self.update_state(
                state="PROGRESS",
                meta={
                    "current": int(progress),
                    "total": 100,
                    "status": f"Processing {file_path}...",
                    "task_id": task_id,
                },
            )

            try:
                # Skip very large files or binary files
                if file_info.get("additions", 0) + file_info.get("deletions", 0) > 1000:
                    logger.info(f"Skipping large file: {file_path}")
                    continue

                # Detect language
                language = language_detector.detect_language_from_filename(file_path)

                # Get file content
                try:
                    file_content_data = github_service.get_file_content(
                        content_repo_url, file_path, head_sha
                    )

                    # Extract the actual text content from the response
                    file_content = (
                        file_content_data.get("content", "")
                        if isinstance(file_content_data, dict)
                        else str(file_content_data)
                    )

                    # Skip binary files
                    if not file_content_data.get("is_text", True):
                        logger.info(f"Skipping binary file: {file_path}")
                        continue

                    # Try to detect language from content if still unknown
                    if not language and file_content:
                        language = language_detector.detect_language_from_content(
                            file_content
                        )

                except Exception as e:
                    logger.warning(f"Could not fetch content for {file_path}: {e}")
                    file_content = ""
                    # Skip files we can't read
                    continue

                # Add to analysis list
                files_for_analysis.append(
                    {
                        "filename": file_path,
                        "language": language,
                        "content": file_content,
                        "patch": file_info.get("patch"),
                        "status": file_info.get("status"),
                        "additions": file_info.get("additions", 0),
                        "deletions": file_info.get("deletions", 0),
                        "changes": file_info.get("changes", 0),
                    }
                )
                analyzed_count += 1

            except Exception as e:
                logger.error(f"Error processing file {file_path}: {e}")

        # Build an ephemeral workspace so the model can investigate the repo;
        # failure degrades gracefully to a toolless review.
        workspace = None
        settings = get_settings()
        if settings.workspace.enabled:
            try:
                manager = WorkspaceManager(
                    root_dir=settings.workspace.root_dir,
                    fetch_depth=settings.workspace.fetch_depth,
                )
                workspace = manager.create(
                    f"https://github.com/{pr_metadata['base']['repo']}",
                    head_sha=pr_metadata["head"]["sha"],
                    base_sha=pr_metadata["base"]["sha"],
                    token=github_token,
                    head_repo_url=f"https://github.com/{pr_metadata['head']['repo']}",
                )
            except WorkspaceError as e:
                logger.warning(f"Workspace unavailable, reviewing without tools: {e}")

        # Push-mode KB injection: index the head worktree, then attach the
        # repo profile and per-file retrieved context. Degrades to a KB-less
        # review on any failure (prepare_kb_context never raises).
        repo_context = None
        if workspace is not None:
            repo_context = run_async_in_celery(
                prepare_kb_context(
                    files_for_analysis,
                    f"https://github.com/{pr_metadata['base']['repo']}",
                    workspace.head_dir,
                    head_sha,
                )
            )

        # Run LangGraph analysis
        run_async_in_celery(
            update_task_status(
                task_uuid, TaskStatus.PROCESSING, 80.0, "Running AI analysis..."
            )
        )

        self.update_state(
            state="PROGRESS",
            meta={
                "current": 85,
                "total": 100,
                "status": "Running AI analysis...",
                "task_id": task_id,
            },
        )

        try:
            analysis_results = run_async_in_celery(
                langgraph_analyzer.analyze_pr(
                    pr_metadata,
                    files_for_analysis,
                    workspace=workspace,
                    repo_context=repo_context,
                    existing_comments=existing_comments,
                )
            )

            # Check if the analysis returned an error result
            if analysis_results.get("status") == "failed":
                error_msg = (
                    f"Analysis failed: {analysis_results.get('error', 'Unknown error')}"
                )
                logger.error(f"AI Agent analysis returned error result: {error_msg}")

                # Mark task as failed with proper error message
                run_async_in_celery(
                    update_task_status(task_uuid, TaskStatus.FAILED, 0.0, error_msg)
                )
                return {"error": error_msg, "task_id": task_id}
            else:
                logger.info("AI Agent analysis completed successfully")

        except Exception as e:
            error_msg = f"Analysis engine failed: {str(e)}"
            logger.opt(exception=True).error("LangGraph analysis failed: {}", e)

            # Mark task as failed with proper error message
            run_async_in_celery(
                update_task_status(task_uuid, TaskStatus.FAILED, 0.0, error_msg)
            )
            return {"error": error_msg, "task_id": task_id}
        finally:
            workspace and workspace.cleanup()

        # Update progress after analysis
        run_async_in_celery(
            update_task_status(
                task_uuid, TaskStatus.PROCESSING, 90.0, "Saving results..."
            )
        )

        # Extract summary from analysis results
        summary = analysis_results.get("summary", {})
        summary["total_files"] = file_count
        summary["files_analyzed"] = analyzed_count

        # Save results to database
        database_results = adapt_analysis_results_for_database(
            analysis_results, files_for_analysis
        )
        run_async_in_celery(
            save_analysis_results(task_uuid, database_results, pr_metadata)
        )

        # Post the review back to the PR (opt-in, fail-open) — only after
        # the analysis succeeded and its results are saved.
        maybe_post_review(
            github_service,
            repo_url,
            pr_number,
            analysis_results,
            files_for_analysis,
            existing_comments,
            post_comments,
        )

        # Mark task as completed
        run_async_in_celery(
            update_task_status(
                task_uuid, TaskStatus.COMPLETED, 100.0, "Analysis completed"
            )
        )

        logger.info(f"Analysis completed for PR #{pr_number}")
        return {
            "task_id": task_id,
            "status": "completed",
            "summary": summary,
            "files_analyzed": analyzed_count,
            "analysis_type": analysis_results.get(
                "analysis_type", "langgraph_analysis"
            ),
        }

    except (
        GitHubAPIException,
        InvalidRepositoryException,
        RateLimitExceededException,
    ) as e:
        # Handle known exceptions
        error_msg = f"GitHub API error: {str(e)}"
        logger.error(error_msg)

        run_async_in_celery(
            update_task_status(task_uuid, TaskStatus.FAILED, 0.0, error_msg)
        )

        return {"error": error_msg, "task_id": task_id}

    except Exception as exc:
        # Handle unexpected exceptions
        error_msg = f"Unexpected error during analysis: {str(exc)}"
        logger.opt(exception=True).error("{}", error_msg)

        run_async_in_celery(
            update_task_status(task_uuid, TaskStatus.FAILED, 0.0, error_msg)
        )

        raise exc  # Re-raise for Celery to handle


def adapt_analysis_results_for_database(
    analysis_results: Dict[str, Any], files_data: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """
    Adapt analysis results from the intelligent workflow to the database format.

    Args:
        analysis_results: Results from the intelligent workflow.
        files_data: Original files data (not used in this adapter but kept for signature consistency).

    Returns:
        A dictionary with 'files' and 'summary' keys, formatted for database saving.
    """
    # The new workflow already returns data in a compatible format.
    # This function now primarily acts as a pass-through and validation step.
    return {
        "files": analysis_results.get("files", {}),
        "summary": analysis_results.get("summary", {}),
    }
