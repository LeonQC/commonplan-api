"""dispatch coalesced index jobs through the transactional outbox

Revision ID: 20261220_0025
Revises: 20261219_0024
"""

from alembic import op

revision = "20261220_0025"
down_revision = "20261219_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE knowledge_index_jobs
            ADD COLUMN dispatch_id varchar(36),
            ADD COLUMN dispatched_at timestamptz;
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE knowledge_index_jobs
            DROP COLUMN dispatched_at,
            DROP COLUMN dispatch_id;
    """)
