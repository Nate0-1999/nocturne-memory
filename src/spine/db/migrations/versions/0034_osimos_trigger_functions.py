"""Rename the curator functions in place so existing trigger bindings survive."""

from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER FUNCTION nocturne_tick_curator_write() RENAME TO osimos_tick_curator_write")
    op.execute(
        "ALTER FUNCTION nocturne_refuse_curator_history_change() "
        "RENAME TO osimos_refuse_curator_history_change"
    )


def downgrade() -> None:
    op.execute("ALTER FUNCTION osimos_tick_curator_write() RENAME TO nocturne_tick_curator_write")
    op.execute(
        "ALTER FUNCTION osimos_refuse_curator_history_change() "
        "RENAME TO nocturne_refuse_curator_history_change"
    )
