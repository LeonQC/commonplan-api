"""Keep browser access credentials in the BFF vault."""
from alembic import op

revision = "20261220_0026"
down_revision = "20261220_0025"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE browser_auth_sessions ADD COLUMN encrypted_access_token text")


def downgrade():
    op.execute("ALTER TABLE browser_auth_sessions DROP COLUMN encrypted_access_token")
