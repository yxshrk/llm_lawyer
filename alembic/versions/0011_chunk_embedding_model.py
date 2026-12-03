"""chunks.embedding_model — record which model produced each vector.

voyage-law-2 and the OpenAI fallback both emit 1024-d vectors, so they fit
the same pgvector column, but they live in different embedding spaces: a
cosine score between them is meaningless. Tagging every vector lets the
retriever compare a query only against chunks embedded by the same model.

Provenance of pre-existing vectors was never recorded. Voyage has always been
the primary embedder, so existing rows are tagged ``voyage-law-2``; a document
known to have been ingested during a Voyage outage should be re-uploaded.

Revision ID: 0011_chunk_embedding_model
Revises: 0010_case_analyses
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0011_chunk_embedding_model"
down_revision = "0010_case_analyses"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chunks", sa.Column("embedding_model", sa.String(64), nullable=True))
    op.execute(
        "UPDATE chunks SET embedding_model = 'voyage-law-2' WHERE embedding IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("chunks", "embedding_model")
