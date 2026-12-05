"""relevance_rubrics — versioned relevance criteria per case.

Revision ID: 0013_relevance_rubric
Revises: 0012_audit_append_only
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0013_relevance_rubric"
down_revision = "0012_audit_append_only"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "relevance_rubrics",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "case_id",
            UUID(as_uuid=True),
            sa.ForeignKey("cases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content", JSONB(), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("case_id", "version"),
    )
    op.create_index("ix_relevance_rubrics_case_id", "relevance_rubrics", ["case_id"])


def downgrade() -> None:
    op.drop_index("ix_relevance_rubrics_case_id", table_name="relevance_rubrics")
    op.drop_table("relevance_rubrics")
