"""Keep a local request with its pinned workflow run and manager thread."""

from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE workflow_run ADD COLUMN request jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE workflow_run DROP COLUMN request")
