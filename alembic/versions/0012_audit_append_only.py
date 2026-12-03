"""Enforce append-only audit_events in the database.

"The API never updates or deletes audit rows" is a property of today's code;
this makes it a property of the table. Direct UPDATE, DELETE and TRUNCATE on
``audit_events`` raise, for every role that connects.

The only modifications allowed are the foreign-key actions Postgres performs
itself, recognised by ``pg_trigger_depth() > 1`` (the row trigger is running
inside a referential-integrity trigger):

* ``documents`` ON DELETE SET NULL — the event survives a document deletion
  with ``document_id`` nulled, and *nothing else* may change in that update.
* ``cases`` ON DELETE CASCADE — removing an entire matter (a retention
  decision) removes its trail with it.

Revision ID: 0012_audit_append_only
Revises: 0011_chunk_embedding_model
"""
from __future__ import annotations

from alembic import op

revision = "0012_audit_append_only"
down_revision = "0011_chunk_embedding_model"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION audit_events_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF pg_trigger_depth() > 1 THEN
                IF TG_OP = 'DELETE' THEN
                    RETURN OLD;  -- cases ON DELETE CASCADE
                END IF;
                IF TG_OP = 'UPDATE'
                   AND NEW.document_id IS NULL
                   AND (to_jsonb(NEW) - 'document_id') = (to_jsonb(OLD) - 'document_id') THEN
                    RETURN NEW;  -- documents ON DELETE SET NULL
                END IF;
            END IF;
            RAISE EXCEPTION 'audit_events is append-only: % rejected', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_append_only_row
            BEFORE UPDATE OR DELETE ON audit_events
            FOR EACH ROW EXECUTE FUNCTION audit_events_append_only();
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_append_only_truncate
            BEFORE TRUNCATE ON audit_events
            FOR EACH STATEMENT EXECUTE FUNCTION audit_events_append_only();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS audit_events_append_only_truncate ON audit_events")
    op.execute("DROP TRIGGER IF EXISTS audit_events_append_only_row ON audit_events")
    op.execute("DROP FUNCTION IF EXISTS audit_events_append_only()")
