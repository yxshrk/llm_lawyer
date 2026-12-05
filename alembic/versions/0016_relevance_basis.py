"""documents.relevancy_basis_id — which exact duplicate a decision copies.

Revision ID: 0016_relevance_basis
Revises: 0015_relevance_signals
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0016_relevance_basis"
down_revision = "0015_relevance_signals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column(
            "relevancy_basis_id",
            UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="SET NULL"),
        ),
    )


def downgrade() -> None:
    op.drop_column("documents", "relevancy_basis_id")
