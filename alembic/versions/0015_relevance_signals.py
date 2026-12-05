"""documents.relevancy_signals — the search signals behind queue order.

Revision ID: 0015_relevance_signals
Revises: 0014_relevance_decisions
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0015_relevance_signals"
down_revision = "0014_relevance_decisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("relevancy_signals", JSONB()))


def downgrade() -> None:
    op.drop_column("documents", "relevancy_signals")
