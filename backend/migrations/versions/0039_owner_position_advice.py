"""Owner position-advice lifecycle (T3b): exit advice for sent owner opportunities.

Each row is one lifecycle event of the owner's recommended position. Until the
Robinhood read-only connection (T10) exists the basis is ``ASSUMED`` (the owner
is assumed to have bought at the recommended entry); T10 appends ``ACTUAL`` rows
for real holdings. Append-only; one row per allocation, basis and event.
"""

from alembic import op

revision = "0039_owner_position_advice"
down_revision = "0038_paper_sizing_v2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE owner_position_advice_events (
          id uuid PRIMARY KEY,
          allocation_id uuid NOT NULL REFERENCES owner_reference_allocations(id),
          basis text NOT NULL CHECK (basis IN ('ASSUMED', 'ACTUAL')),
          event_code text NOT NULL CHECK (event_code IN (
            'ENTERED', 'NOT_FILLED', 'PARTIAL_PROFIT', 'STOP_HIT', 'TIME_EXIT'
          )),
          session_date date NOT NULL,
          price numeric NOT NULL CHECK (price >= 0),
          quantity numeric NOT NULL CHECK (quantity >= 0),
          remaining_quantity numeric NOT NULL CHECK (remaining_quantity >= 0),
          stop_after numeric,
          detail jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at timestamptz NOT NULL,
          UNIQUE (allocation_id, basis, event_code)
        )
    """)
    op.execute(
        "CREATE TRIGGER owner_position_advice_events_append_only BEFORE UPDATE OR DELETE "
        "ON owner_position_advice_events FOR EACH ROW "
        "EXECUTE FUNCTION prevent_m2_journal_mutation()"
    )
    op.execute(
        "CREATE TRIGGER owner_position_advice_events_no_truncate BEFORE TRUNCATE "
        "ON owner_position_advice_events FOR EACH STATEMENT "
        "EXECUTE FUNCTION prevent_m2_journal_mutation()"
    )


def downgrade() -> None:
    raise RuntimeError("0039 is forward-only; preserve owner advice history")
