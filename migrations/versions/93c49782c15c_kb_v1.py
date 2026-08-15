"""Knowledge base v1 tables with hybrid search indexes

Revision ID: 93c49782c15c
Revises: e60ea05371b9
Create Date: 2026-08-12 09:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel
from pgvector.sqlalchemy import Vector

# revision identifiers, used by Alembic.
revision: str = "93c49782c15c"
down_revision: Union[str, Sequence[str], None] = "e60ea05371b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

EMBEDDING_DIM = 1536


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "kb_repos",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("url", sqlmodel.sql.sqltypes.AutoString(length=500), nullable=False),
        sa.Column(
            "last_indexed_sha",
            sqlmodel.sql.sqltypes.AutoString(length=64),
            nullable=True,
        ),
        sa.Column("profile", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_kb_repos_url"), "kb_repos", ["url"], unique=True)

    op.create_table(
        "code_symbols",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column(
            "path", sqlmodel.sql.sqltypes.AutoString(length=2000), nullable=False
        ),
        sa.Column(
            "qualified_name",
            sqlmodel.sql.sqltypes.AutoString(length=1000),
            nullable=False,
        ),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(length=20), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column(
            "signature", sqlmodel.sql.sqltypes.AutoString(length=2000), nullable=False
        ),
        sa.Column("docstring", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["repo_id"],
            ["kb_repos.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_code_symbols_repo_id_qualified_name",
        "code_symbols",
        ["repo_id", "qualified_name"],
        unique=False,
    )

    op.create_table(
        "code_edges",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column(
            "src_qualified_name",
            sqlmodel.sql.sqltypes.AutoString(length=1000),
            nullable=False,
        ),
        sa.Column(
            "dst_name", sqlmodel.sql.sqltypes.AutoString(length=1000), nullable=False
        ),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["repo_id"],
            ["kb_repos.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_code_edges_repo_id_dst_name",
        "code_edges",
        ["repo_id", "dst_name"],
        unique=False,
    )

    op.create_table(
        "code_chunks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column(
            "path", sqlmodel.sql.sqltypes.AutoString(length=2000), nullable=False
        ),
        sa.Column(
            "symbol", sqlmodel.sql.sqltypes.AutoString(length=1000), nullable=False
        ),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("content", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("embedding", Vector(EMBEDDING_DIM), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["repo_id"],
            ["kb_repos.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_code_chunks_repo_id"), "code_chunks", ["repo_id"], unique=False
    )
    op.execute(
        """ALTER TABLE code_chunks ADD COLUMN tsv tsvector
           GENERATED ALWAYS AS (to_tsvector('english', left(content, 100000))) STORED"""
    )
    op.execute("CREATE INDEX ix_code_chunks_tsv ON code_chunks USING GIN (tsv)")
    op.execute(
        "CREATE INDEX ix_code_chunks_embedding ON code_chunks "
        "USING hnsw (embedding vector_cosine_ops)"
    )

    op.create_table(
        "knowledge_notes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("layer", sqlmodel.sql.sqltypes.AutoString(length=20), nullable=False),
        sa.Column("claim", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column(
            "source", sqlmodel.sql.sqltypes.AutoString(length=2000), nullable=False
        ),
        sa.Column("trust", sa.Float(), nullable=False),
        sa.Column("embedding", Vector(EMBEDDING_DIM), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["repo_id"],
            ["kb_repos.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_knowledge_notes_repo_id"), "knowledge_notes", ["repo_id"], unique=False
    )
    op.execute(
        """ALTER TABLE knowledge_notes ADD COLUMN tsv tsvector
           GENERATED ALWAYS AS (to_tsvector('english', left(claim, 100000))) STORED"""
    )
    op.execute("CREATE INDEX ix_knowledge_notes_tsv ON knowledge_notes USING GIN (tsv)")
    op.execute(
        "CREATE INDEX ix_knowledge_notes_embedding ON knowledge_notes "
        "USING hnsw (embedding vector_cosine_ops)"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP INDEX IF EXISTS ix_knowledge_notes_embedding")
    op.execute("DROP INDEX IF EXISTS ix_knowledge_notes_tsv")
    op.drop_index(op.f("ix_knowledge_notes_repo_id"), table_name="knowledge_notes")
    op.drop_table("knowledge_notes")
    op.execute("DROP INDEX IF EXISTS ix_code_chunks_embedding")
    op.execute("DROP INDEX IF EXISTS ix_code_chunks_tsv")
    op.drop_index(op.f("ix_code_chunks_repo_id"), table_name="code_chunks")
    op.drop_table("code_chunks")
    op.drop_index("ix_code_edges_repo_id_dst_name", table_name="code_edges")
    op.drop_table("code_edges")
    op.drop_index("ix_code_symbols_repo_id_qualified_name", table_name="code_symbols")
    op.drop_table("code_symbols")
    op.drop_index(op.f("ix_kb_repos_url"), table_name="kb_repos")
    op.drop_table("kb_repos")
