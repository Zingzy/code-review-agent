"""
Knowledge-base persistence layer.

KBStore reindexes a repository worktree into the KB tables (full reindex
per new head SHA) and manages the per-repo convention profile. Every
public method degrades: a KB failure never kills a review.
"""

from typing import Any, AsyncContextManager, Callable, Dict, List, Optional

from sqlalchemy import delete, select

from app.config.database import get_database_manager
from app.config.settings import KBConfig
from app.models.kb import CodeChunk, CodeEdge, CodeSymbol, KBRepo, KnowledgeNote
from app.services.kb.embeddings import embed_texts
from app.services.kb.indexer import parse_python_file, walk_repo
from app.services.kb.miner import mine_agent_docs, mine_comments
from app.utils.logger import logger


class KBStore:
    """Upserts indexer/miner output into Postgres and serves the profile."""

    def __init__(
        self,
        session_factory: Optional[Callable[[], AsyncContextManager]] = None,
    ):
        """Args:
        session_factory: Callable returning an async session context
            manager (tests inject a fake). Defaults to the global
            database manager's `get_session`.
        """
        self._session_factory = session_factory

    def _sessions(self) -> AsyncContextManager:
        if self._session_factory is not None:
            return self._session_factory()
        db_manager = get_database_manager()
        if not db_manager._initialized:
            db_manager.initialize()
        return db_manager.get_session()

    async def _get_repo(self, session, repo_url: str) -> Optional[KBRepo]:
        result = await session.execute(select(KBRepo).where(KBRepo.url == repo_url))
        return result.scalars().first()

    async def ensure_indexed(
        self, repo_url: str, root_dir: str, head_sha: str, kb_config: KBConfig
    ) -> Optional[KBRepo]:
        """Index the worktree at root_dir unless head_sha is already indexed.

        Full reindex: deletes the repo's symbols, edges, chunks, and notes
        before re-inserting. Any exception logs a warning and returns None —
        a KB failure never kills a review.
        """
        try:
            async with self._sessions() as session:
                repo = await self._get_repo(session, repo_url)
                if repo is None:
                    repo = KBRepo(url=repo_url)
                    session.add(repo)
                    await session.flush()
                if repo.last_indexed_sha == head_sha:
                    logger.debug(
                        f"KB already indexed at {head_sha[:10]} for {repo_url}"
                    )
                    return repo

                for model in (CodeSymbol, CodeEdge, CodeChunk, KnowledgeNote):
                    await session.execute(
                        delete(model).where(model.repo_id == repo.id)
                    )

                rows = await self._build_rows(repo, root_dir, head_sha, kb_config)
                session.add_all(rows)
                repo.last_indexed_sha = head_sha
                await session.commit()
                logger.info(
                    f"KB indexed {repo_url} at {head_sha[:10]}: {len(rows)} rows"
                )
                return repo
        except Exception as e:
            logger.warning(
                f"KB indexing failed for {repo_url}, reviewing without KB: {e}"
            )
            return None

    async def _build_rows(
        self, repo: KBRepo, root_dir: str, head_sha: str, kb_config: KBConfig
    ) -> List[Any]:
        """Walk the worktree into ORM rows, embedding texts when configured."""
        symbols: List[CodeSymbol] = []
        edges: List[CodeEdge] = []
        chunks: List[CodeChunk] = []
        notes: List[KnowledgeNote] = []

        for rel_path, source in walk_repo(root_dir, kb_config.max_file_kb):
            parsed = parse_python_file(rel_path, source)
            symbols.extend(
                CodeSymbol(repo_id=repo.id, **vars(rec)) for rec in parsed.symbols
            )
            edges.extend(
                CodeEdge(repo_id=repo.id, **vars(rec)) for rec in parsed.edges
            )
            chunks.extend(
                CodeChunk(repo_id=repo.id, **vars(rec)) for rec in parsed.chunks
            )
            notes.extend(
                KnowledgeNote(repo_id=repo.id, **vars(rec))
                for rec in mine_comments(rel_path, source, head_sha)
            )
        notes.extend(
            KnowledgeNote(repo_id=repo.id, **vars(rec))
            for rec in mine_agent_docs(root_dir)
        )

        if kb_config.embedding_model and (chunks or notes):
            texts = [c.content for c in chunks] + [n.claim for n in notes]
            vectors = await embed_texts(
                texts, kb_config.embedding_model, kb_config.embedding_dim
            )
            if vectors is not None:
                for row, vector in zip([*chunks, *notes], vectors):
                    row.embedding = vector

        return [*symbols, *edges, *chunks, *notes]

    async def get_profile(self, repo_url: str) -> Optional[Dict[str, Any]]:
        """The stored convention profile for a repo, or None."""
        async with self._sessions() as session:
            repo = await self._get_repo(session, repo_url)
            return repo.profile if repo else None

    async def save_profile(self, repo_url: str, profile: Dict[str, Any]) -> None:
        """Persist the convention profile, creating the repo row if needed."""
        async with self._sessions() as session:
            repo = await self._get_repo(session, repo_url)
            if repo is None:
                repo = KBRepo(url=repo_url)
            repo.profile = profile
            session.add(repo)
            await session.commit()


__all__ = ["KBStore"]
