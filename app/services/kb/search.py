"""
Hybrid knowledge-base search.

Runs up to three rankers over the KB tables — full-text (chunks + notes),
vector similarity (when a query embedding is available), and symbol-name
prefix lookup — and fuses them with reciprocal rank fusion. SQL is raw
text against the generated tsv columns and pgvector operators; its
correctness is proven by the docker e2e, unit tests mock the session.
"""

import re
from pathlib import Path
from typing import Any, Dict, Hashable, List, Optional, Sequence
from uuid import UUID

from sqlalchemy import text

# RRF constant: score = sum(1 / (RRF_K + rank)) over rankers.
RRF_K = 60

# Hit snippets are prompt fodder; keep them short.
SNIPPET_CHARS = 400

Hit = Dict[str, Any]

_FTS_CHUNKS = text(
    """
    SELECT id, path, symbol, start_line, end_line, content,
           ts_rank(tsv, plainto_tsquery('english', :query)) AS rank_score
    FROM code_chunks
    WHERE repo_id = :repo_id
      AND tsv @@ plainto_tsquery('english', :query)
    ORDER BY rank_score DESC
    LIMIT :k
    """
)

_FTS_NOTES = text(
    """
    SELECT id, claim, source,
           ts_rank(tsv, plainto_tsquery('english', :query)) AS rank_score
    FROM knowledge_notes
    WHERE repo_id = :repo_id
      AND tsv @@ plainto_tsquery('english', :query)
    ORDER BY rank_score DESC
    LIMIT :k
    """
)

_VECTOR_CHUNKS = text(
    """
    SELECT id, path, symbol, start_line, end_line, content,
           embedding <=> CAST(:emb AS vector) AS distance
    FROM code_chunks
    WHERE repo_id = :repo_id AND embedding IS NOT NULL
    ORDER BY distance
    LIMIT :k
    """
)

_VECTOR_NOTES = text(
    """
    SELECT id, claim, source,
           embedding <=> CAST(:emb AS vector) AS distance
    FROM knowledge_notes
    WHERE repo_id = :repo_id AND embedding IS NOT NULL
    ORDER BY distance
    LIMIT :k
    """
)

_SYMBOLS = text(
    """
    SELECT id, path, qualified_name, kind, start_line, end_line,
           signature, docstring
    FROM code_symbols
    WHERE repo_id = :repo_id AND qualified_name ILIKE :query || '%'
    LIMIT :k
    """
)


def rrf_fuse(rankings: Sequence[Sequence[Hashable]]) -> List[Hashable]:
    """Fuse ranked key lists with reciprocal rank fusion.

    score(key) = sum over rankings of 1 / (RRF_K + rank). Returns keys
    ordered best-first; ties keep first-seen order (sort is stable).
    """
    scores = _rrf_scores(rankings)
    return sorted(scores, key=lambda key: -scores[key])


def _rrf_scores(rankings: Sequence[Sequence[Hashable]]) -> Dict[Hashable, float]:
    scores: Dict[Hashable, float] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking):
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
    return scores


def _chunk_hit(row) -> tuple:
    key = ("chunk", row.id)
    return key, {
        "kind": "chunk",
        "path": row.path,
        "symbol_or_claim": row.symbol,
        "snippet": (row.content or "")[:SNIPPET_CHARS],
        "source": f"{row.path}:{row.start_line}-{row.end_line}",
        "score": 0.0,
    }


def _note_hit(row) -> tuple:
    key = ("note", row.id)
    claim = (row.claim or "")[:SNIPPET_CHARS]
    return key, {
        "kind": "note",
        "path": row.source,
        "symbol_or_claim": claim,
        "snippet": claim,
        "source": row.source,
        "score": 0.0,
    }


def _symbol_hit(row) -> tuple:
    key = ("symbol", row.id)
    snippet = f"{row.qualified_name}{row.signature or ''}"
    if row.docstring:
        snippet += f" — {row.docstring}"
    return key, {
        "kind": "symbol",
        "path": row.path,
        "symbol_or_claim": row.qualified_name,
        "snippet": snippet[:SNIPPET_CHARS],
        "source": f"{row.path}:{row.start_line}",
        "score": 0.0,
    }


async def kb_search(
    session,
    repo_id: UUID,
    query: str,
    k: int = 8,
    query_embedding: Optional[List[float]] = None,
) -> List[Hit]:
    """Hybrid FTS + vector + symbol search, RRF-fused, best k hits.

    The vector ranker only runs when a query_embedding is provided
    (no embedding model configured → FTS-only, by design).
    """
    hits_by_key: Dict[tuple, Hit] = {}

    async def run(statement, params, builder, order_attr=None) -> List[tuple]:
        """Execute one ranker; returns (key, order_value) pairs in row order."""
        result = await session.execute(statement, params)
        entries = []
        for row in result.all():
            key, hit = builder(row)
            hits_by_key.setdefault(key, hit)
            entries.append((key, getattr(row, order_attr, 0.0) if order_attr else 0.0))
        return entries

    def merged(entries: List[tuple], reverse: bool) -> List[tuple]:
        """One ranking from two tables' entries, ordered by their SQL score."""
        return [
            key
            for key, _ in sorted(
                entries, key=lambda e: -e[1] if reverse else e[1]
            )
        ]

    fts_params = {"repo_id": repo_id, "query": query, "k": k}
    chunk_entries = await run(_FTS_CHUNKS, fts_params, _chunk_hit, "rank_score")
    note_entries = await run(_FTS_NOTES, fts_params, _note_hit, "rank_score")
    rankings = [merged(chunk_entries + note_entries, reverse=True)]

    if query_embedding is not None:
        vec_params = {
            "repo_id": repo_id,
            "emb": str(list(query_embedding)),
            "k": k,
        }
        vec_chunks = await run(_VECTOR_CHUNKS, vec_params, _chunk_hit, "distance")
        vec_notes = await run(_VECTOR_NOTES, vec_params, _note_hit, "distance")
        rankings.append(merged(vec_chunks + vec_notes, reverse=False))

    symbol_entries = await run(_SYMBOLS, fts_params, _symbol_hit)
    rankings.append([key for key, _ in symbol_entries])

    scores = _rrf_scores(rankings)
    ordered = sorted(scores, key=lambda key: -scores[key])[:k]
    hits = []
    for key in ordered:
        hit = hits_by_key[key]
        hit["score"] = scores[key]
        hits.append(hit)
    return hits


# Symbol definitions added or removed by a diff, for query building.
_PATCH_SYMBOL = re.compile(r"^[+\-@].*?\b(?:def|class)\s+([A-Za-z_]\w*)", re.M)


def build_file_query(filename: str, patch: Optional[str]) -> str:
    """Retrieval query for a changed file: name stem + changed symbol names."""
    terms = [Path(filename).stem]
    if patch:
        for match in _PATCH_SYMBOL.finditer(patch):
            name = match.group(1)
            if name not in terms:
                terms.append(name)
    return " ".join(terms[:9])


__all__ = ["Hit", "RRF_K", "build_file_query", "kb_search", "rrf_fuse"]
