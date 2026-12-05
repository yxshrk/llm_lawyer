"""documents: what a relevance decision rests on.

Adds the rubric issues a document bears on, the verified quotes behind the
decision, who made it (``ai`` or ``lawyer``) and the rubric version it was
made under. Labels written by the earlier similarity-threshold pass have no
rubric, so they read as out of date and are reviewed again on the next run.

Revision ID: 0014_relevance_decisions
Revises: 0013_relevance_rubric
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0014_relevance_decisions"
down_revision = "0013_relevance_rubric"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("relevancy_issues", JSONB()))
    op.add_column("documents", sa.Column("relevancy_evidence", JSONB()))
    op.add_column("documents", sa.Column("relevancy_source", sa.String(16)))
    op.add_column(
        "documents",
        sa.Column(
            "relevancy_rubric_id",
            UUID(as_uuid=True),
            sa.ForeignKey("relevance_rubrics.id", ondelete="SET NULL"),
        ),
    )
    op.execute("UPDATE documents SET relevancy_source = 'ai' WHERE relevancy_label IS NOT NULL")


def downgrade() -> None:
    op.drop_column("documents", "relevancy_rubric_id")
    op.drop_column("documents", "relevancy_source")
    op.drop_column("documents", "relevancy_evidence")
    op.drop_column("documents", "relevancy_issues")
