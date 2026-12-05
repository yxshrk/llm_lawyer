"""Measuring relevance review: the AI's own label, and QC samples.

``documents.relevancy_ai_label`` keeps what the AI said after a lawyer
decides. ``relevance_samples`` records each random sample drawn for a
lawyer to check, so precision and elusion are estimated from documents that
were chosen at random rather than ones a lawyer happened to open.

Revision ID: 0017_relevance_measurement
Revises: 0016_relevance_basis
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0017_relevance_measurement"
down_revision = "0016_relevance_basis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("relevancy_ai_label", sa.String(32)))
    op.execute(
        "UPDATE documents SET relevancy_ai_label = relevancy_label "
        "WHERE relevancy_source IN ('ai', 'duplicate')"
    )
    op.create_table(
        "relevance_samples",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "case_id",
            UUID(as_uuid=True),
            sa.ForeignKey("cases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stratum", sa.String(16), nullable=False),
        sa.Column("population", sa.Integer(), nullable=False),
        sa.Column("document_ids", JSONB(), nullable=False),
        sa.Column(
            "rubric_id",
            UUID(as_uuid=True),
            sa.ForeignKey("relevance_rubrics.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_relevance_samples_case_id", "relevance_samples", ["case_id"])


def downgrade() -> None:
    op.drop_index("ix_relevance_samples_case_id", table_name="relevance_samples")
    op.drop_table("relevance_samples")
    op.drop_column("documents", "relevancy_ai_label")
