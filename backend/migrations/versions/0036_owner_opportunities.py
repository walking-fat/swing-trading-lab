"""Durable reference budget and user-attested manual execution evidence."""

from alembic import op

revision = "0036_owner_opportunities"
down_revision = "0035_exit_unsent_abandonment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE owner_reference_allocations (
          id uuid PRIMARY KEY, setup_key varchar(64) NOT NULL UNIQUE,
          symbol varchar(15) NOT NULL, source jsonb NOT NULL,
          reserved_cash numeric NOT NULL CHECK(reserved_cash>=0),
          reserved_risk numeric NOT NULL CHECK(reserved_risk>=0),
          state text NOT NULL CHECK(state IN ('RESERVED','USER_FILLED','RELEASED')),
          created_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE owner_manual_feedback (
          id uuid PRIMARY KEY, external_id varchar(128) NOT NULL UNIQUE,
          allocation_id uuid NOT NULL REFERENCES owner_reference_allocations(id),
          payload jsonb NOT NULL, recorded_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE FUNCTION guard_owner_reference_identity() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
            RAISE EXCEPTION 'reference history cannot be removed';
          END IF;
          IF (NEW.id, NEW.setup_key, NEW.symbol, NEW.source, NEW.created_at)
              IS DISTINCT FROM (OLD.id, OLD.setup_key, OLD.symbol, OLD.source, OLD.created_at)
              OR OLD.state = 'RELEASED'
              OR NEW.reserved_cash < OLD.reserved_cash
              OR NEW.reserved_risk < OLD.reserved_risk THEN
            RAISE EXCEPTION 'reference identity and conservative reservations are immutable';
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER owner_reference_identity BEFORE UPDATE OR DELETE
        ON owner_reference_allocations FOR EACH ROW
        EXECUTE FUNCTION guard_owner_reference_identity()
    """)
    for table in ("owner_reference_allocations", "owner_manual_feedback"):
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )
    op.execute(
        "CREATE TRIGGER owner_manual_feedback_append_only BEFORE UPDATE OR DELETE "
        "ON owner_manual_feedback FOR EACH ROW "
        "EXECUTE FUNCTION prevent_m2_journal_mutation()"
    )


def downgrade() -> None:
    raise RuntimeError("0036 is forward-only; preserve advice and manual execution history")
