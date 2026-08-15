"""
Knowledge Base Models

Per-repo persistent memory: code symbols, call/import edges, AST-boundary
chunks, and mined knowledge notes. The `tsv` full-text columns on chunks
and notes are generated columns created in the migration, not mapped here.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlmodel import Column, Field, JSON, SQLModel

# Dimensionality of stored embeddings (matches KBConfig.embedding_dim default).
EMBEDDING_DIM = 1536


class KBRepo(SQLModel, table=True):
    """A repository tracked by the knowledge base."""

    __tablename__ = "kb_repos"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    url: str = Field(max_length=500, unique=True, index=True)
    last_indexed_sha: Optional[str] = Field(default=None, max_length=64)
    profile: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=lambda: datetime.now())


class CodeSymbol(SQLModel, table=True):
    """A function, class, or method discovered by the AST indexer."""

    __tablename__ = "code_symbols"
    __table_args__ = (
        sa.Index("ix_code_symbols_repo_id_qualified_name", "repo_id", "qualified_name"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    repo_id: UUID = Field(foreign_key="kb_repos.id")
    path: str = Field(max_length=2000)
    qualified_name: str = Field(max_length=1000)
    kind: str = Field(max_length=20)  # function | class | method
    start_line: int
    end_line: int
    signature: str = Field(max_length=2000)
    docstring: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now())


class CodeEdge(SQLModel, table=True):
    """A call or import reference between names.

    Names, not FKs: v1 records unresolved references; resolution quality
    improves later.
    """

    __tablename__ = "code_edges"
    __table_args__ = (
        sa.Index("ix_code_edges_repo_id_dst_name", "repo_id", "dst_name"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    repo_id: UUID = Field(foreign_key="kb_repos.id")
    src_qualified_name: str = Field(max_length=1000)
    dst_name: str = Field(max_length=1000)
    kind: str = Field(max_length=20)  # call | import
    created_at: datetime = Field(default_factory=lambda: datetime.now())


class CodeChunk(SQLModel, table=True):
    """An AST-boundary source chunk for hybrid FTS + vector search."""

    __tablename__ = "code_chunks"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    repo_id: UUID = Field(foreign_key="kb_repos.id", index=True)
    path: str = Field(max_length=2000)
    symbol: str = Field(max_length=1000)
    start_line: int
    end_line: int
    content: str
    embedding: Optional[List[float]] = Field(
        default=None, sa_column=Column(Vector(EMBEDDING_DIM))
    )
    created_at: datetime = Field(default_factory=lambda: datetime.now())


class KnowledgeNote(SQLModel, table=True):
    """A mined claim about the repo (convention, rationale, or operational)."""

    __tablename__ = "knowledge_notes"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    repo_id: UUID = Field(foreign_key="kb_repos.id", index=True)
    layer: str = Field(max_length=20)  # convention | rationale | operational
    claim: str
    source: str = Field(max_length=2000)  # path:line@sha or doc path
    trust: float = Field(default=0.5, ge=0.0, le=1.0)
    embedding: Optional[List[float]] = Field(
        default=None, sa_column=Column(Vector(EMBEDDING_DIM))
    )
    created_at: datetime = Field(default_factory=lambda: datetime.now())


__all__ = [
    "EMBEDDING_DIM",
    "KBRepo",
    "CodeSymbol",
    "CodeEdge",
    "CodeChunk",
    "KnowledgeNote",
]
