"""Bound input-token count calls with immutable reservations and outcomes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0032_input_token_budget"
down_revision = "0031_planner_unavailability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "input_token_requests",
        sa.Column("logical_key", sa.String(64), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("request_value", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
    )
    op.create_table(
        "input_token_attempts",
        sa.Column("logical_key", sa.String(64),
                  sa.ForeignKey("input_token_requests.logical_key"), primary_key=True),
        sa.Column("attempt", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.CheckConstraint("attempt IN (1, 2)"),
    )
    op.create_table(
        "input_token_results",
        sa.Column("logical_key", sa.String(64), primary_key=True),
        sa.Column("attempt", sa.Integer(), primary_key=True),
        sa.Column("input_tokens", sa.Integer()),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.ForeignKeyConstraint(
            ["logical_key", "attempt"],
            ["input_token_attempts.logical_key", "input_token_attempts.attempt"],
        ),
        sa.CheckConstraint("(reason_code = 'COUNTED' AND input_tokens >= 0 "
                           "AND input_tokens IS NOT NULL) OR "
                           "(reason_code = 'COUNT_UNAVAILABLE' AND input_tokens IS NULL)"),
    )
    for table in ("input_token_requests", "input_token_attempts", "input_token_results"):
        for suffix, operation, scope in (
            ("append_only", "UPDATE OR DELETE", "ROW"),
            ("no_truncate", "TRUNCATE", "STATEMENT"),
        ):
            op.execute(f"CREATE TRIGGER {table}_{suffix} BEFORE {operation} ON {table} "
                       f"FOR EACH {scope} EXECUTE FUNCTION prevent_m2_journal_mutation()")


def downgrade() -> None:
    raise RuntimeError("Input-token count evidence is forward-only.")
