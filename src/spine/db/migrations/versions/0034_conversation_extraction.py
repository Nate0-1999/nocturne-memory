"""Remember extraction model choices and resume conversation jobs after delivery failures."""

from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE TABLE extractor_model_policy (LIKE curator_model_policy INCLUDING ALL)")
    op.execute("""CREATE TRIGGER extractor_model_policy_append_only BEFORE UPDATE OR DELETE
        ON extractor_model_policy FOR EACH ROW
        EXECUTE FUNCTION nocturne_refuse_curator_history_change()""")
    op.execute("""CREATE TABLE conversation_extraction (
        principal_id text NOT NULL, host text NOT NULL, thread text NOT NULL,
        scope text NOT NULL, tail text NOT NULL,
        worker uuid, lease_until timestamptz, prepared jsonb, result jsonb,
        PRIMARY KEY (principal_id, host, thread, scope, tail)
    )""")


def downgrade() -> None:
    op.execute("DROP TABLE conversation_extraction")
    op.execute("DROP TABLE extractor_model_policy")
