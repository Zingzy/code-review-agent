"""
Optional embeddings for knowledge-base chunks and notes.

A thin wrapper over `litellm.aembedding`: batches inputs, and on any
provider failure returns None so callers store NULL embeddings and
search degrades to FTS-only. Embeddings are an enhancement, never a
requirement.
"""

from typing import List, Optional

import litellm

from app.utils.logger import logger

# Providers cap batch sizes; 64 is comfortably under every common limit.
_BATCH_SIZE = 64


async def embed_texts(
    texts: List[str], model: str, dim: int
) -> Optional[List[List[float]]]:
    """Embed texts in batches, returning one vector per input text.

    Returns None (with a single warning) on any failure — the caller
    stores NULL embeddings and hybrid search runs FTS-only.
    """
    if not texts:
        return []

    vectors: List[List[float]] = []
    try:
        for start in range(0, len(texts), _BATCH_SIZE):
            batch = texts[start : start + _BATCH_SIZE]
            response = await litellm.aembedding(
                model=model, input=batch, dimensions=dim
            )
            for item in response.data:
                embedding = (
                    item["embedding"] if isinstance(item, dict) else item.embedding
                )
                vectors.append(embedding)
    except Exception as e:
        logger.warning(
            f"Embedding via {model} failed, storing without vectors: {e}"
        )
        return None

    return vectors
