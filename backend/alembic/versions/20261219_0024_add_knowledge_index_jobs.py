"""coalesce database knowledge source updates

Revision ID: 20261219_0024
Revises: 20261114_0023
"""

from alembic import op

revision = "20261219_0024"
down_revision = "20261114_0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE knowledge_index_jobs (
            source_type varchar(40) NOT NULL,
            source_id varchar(36) NOT NULL,
            workspace_id varchar(36) NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            generation varchar(36) NOT NULL,
            first_pending_at timestamptz NOT NULL,
            deadline_at timestamptz NOT NULL,
            due_at timestamptz NOT NULL,
            lease_token varchar(36),
            lease_generation varchar(36),
            lease_until timestamptz,
            attempts integer NOT NULL DEFAULT 0,
            failed_at timestamptz,
            error_code varchar(80),
            PRIMARY KEY (source_type, source_id)
        );
        CREATE INDEX ix_knowledge_index_jobs_due
            ON knowledge_index_jobs (due_at) WHERE failed_at IS NULL;
    """)


def downgrade() -> None:
    op.execute("DROP TABLE knowledge_index_jobs")
