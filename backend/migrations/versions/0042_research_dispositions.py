"""Append-only research disposition ledger (W-01g; ledger items A-05 and N-05).

One row per disposition of an AI research proposal (a strategy hypothesis, a
weekly critique experiment, or a manual/owner-decision reference). Rows are
never updated or deleted: a DEFERRED proposal gets a later REGISTERED or
REJECTED row under a new idempotency key, and a retried identical event is
refused by the unique idempotency key. UPDATE, DELETE and TRUNCATE are
rejected by triggers using the shared ``prevent_m2_journal_mutation`` function
(0003), the same pattern as the other append-only journals.

The downgrade drops the table only while it is empty, so it can never discard
recorded dispositions; on a disposable test database it is a clean round trip.
"""

from alembic import op

revision = "0042_research_dispositions"
down_revision = "0041_exit_stop_replace"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE research_dispositions (
          id uuid PRIMARY KEY,
          proposal_id text NOT NULL CHECK (length(btrim(proposal_id)) BETWEEN 1 AND 200),
          proposal_source text NOT NULL
            CHECK (proposal_source IN ('HYPOTHESIS', 'WEEKLY_CRITIQUE', 'MANUAL')),
          proposed_at timestamptz NOT NULL,
          disposition text NOT NULL
            CHECK (disposition IN ('REGISTERED', 'REJECTED', 'DEFERRED')),
          reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 2000),
          reviewer text NOT NULL CHECK (length(btrim(reviewer)) BETWEEN 1 AND 64),
          strategy_hash text,
          data_hash text,
          evidence_ref text CHECK (evidence_ref IS NULL OR length(btrim(evidence_ref)) > 0),
          recorded_at timestamptz NOT NULL,
          idempotency_key text NOT NULL
            CONSTRAINT uq_research_dispositions_idempotency_key UNIQUE
            CHECK (length(btrim(idempotency_key)) BETWEEN 1 AND 256),
          CONSTRAINT ck_research_dispositions_recorded_after_proposed
            CHECK (recorded_at >= proposed_at)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_research_dispositions_proposal_latest ON research_dispositions "
        "(proposal_source, proposal_id, recorded_at DESC, id DESC)"
    )
    op.execute(
        "CREATE INDEX ix_research_dispositions_recorded_at ON research_dispositions "
        "(recorded_at)"
    )
    op.execute(
        """
        CREATE TRIGGER research_dispositions_append_only
        BEFORE UPDATE OR DELETE ON research_dispositions
        FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER research_dispositions_no_truncate
        BEFORE TRUNCATE ON research_dispositions
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )


def downgrade() -> None:
    # Refuses (and changes nothing) once any disposition was recorded: the
    # ledger is evidence and is never discarded by a schema rollback.
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM research_dispositions) THEN
            RAISE EXCEPTION
              '0042 downgrade refused: research_dispositions holds recorded rows';
          END IF;
        END $$
        """
    )
    op.execute("DROP TABLE research_dispositions")
