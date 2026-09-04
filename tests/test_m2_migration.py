import importlib.util
import io
import unittest
from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "versions" / "0003_m2_paper_execution_journal.py"
RECOVERY_MIGRATION = ROOT / "migrations" / "versions" / "0004_m2_worker_recovery.py"
WORKFLOW_MIGRATION = ROOT / "migrations" / "versions" / "0005_m2_paper_workflow_journal.py"
CHECKPOINT_MIGRATION = ROOT / "migrations" / "versions" / "0006_m2_unattended_checkpoint.py"
EXIT_MIGRATION = ROOT / "migrations" / "versions" / "0007_m2_paper_exit_journal.py"
KNOWN_ORDERS_MIGRATION = (
    ROOT / "migrations" / "versions" / "0008_ps020_known_recent_order_checkpoint.py"
)
ORDER_SEMANTICS_MIGRATION = (
    ROOT / "migrations" / "versions" / "0009_ps026_recent_order_semantics.py"
)
BAR_REVISIONS_MIGRATION = ROOT / "migrations" / "versions" / "0010_ps038_daily_bar_revisions.py"
PORTFOLIO_SEED_MIGRATION = ROOT / "migrations" / "versions" / "0011_seed_champion_portfolio.py"
ADVISOR_REPORT_MIGRATION = ROOT / "migrations" / "versions" / "0012_advisor_reports.py"
PRE_PS042_CANCELLATION_MIGRATION = (
    ROOT / "migrations" / "versions" / "0013_cancel_pre_ps042_plans.py"
)
SHADOW_OUTCOME_MIGRATION = ROOT / "migrations" / "versions" / "0014_shadow_candidate_outcomes.py"
THREE_SLOT_MIGRATION = ROOT / "migrations" / "versions" / "0015_three_slot_portfolio_policy.py"
NOTIFICATION_MIGRATION = ROOT / "migrations" / "versions" / "0016_notification_outbox.py"
UNIVERSE_DISCOVERY_MIGRATION = ROOT / "migrations" / "versions" / "0017_universe_discovery.py"
UNIVERSE_ENRICHMENT_MIGRATION = ROOT / "migrations" / "versions" / "0018_universe_enrichment.py"
STRATEGY_GOVERNANCE_MIGRATION = (
    ROOT / "migrations" / "versions" / "0019_autonomous_strategy_governance.py"
)
THREE_SLOT_INDEX_MIGRATION = ROOT / "migrations" / "versions" / "0020_remove_single_plan_index.py"
PAPER_CAPITAL_MIGRATION = ROOT / "migrations" / "versions" / "0021_paper_capital_100k.py"
EVALUATION_ENVELOPE_MIGRATION = ROOT / "migrations" / "versions" / "0022_evaluation_envelope.py"
PAPER_RESEARCH_CAPACITY_MIGRATION = (
    ROOT / "migrations" / "versions" / "0023_paper_research_12slot.py"
)
DYNAMIC_PAPER_UNIVERSE_MIGRATION = (
    ROOT / "migrations" / "versions" / "0024_dynamic_paper_universe.py"
)
PAPER_STRATEGY_RUNTIME_MIGRATION = (
    ROOT / "migrations" / "versions" / "0025_paper_strategy_runtime.py"
)


class M2MigrationTest(unittest.TestCase):
    def test_offline_upgrade_compiles_all_m2_journal_tables(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(config, "0002_m1_vertical_slice:head", sql=True)
        sql = output.getvalue()
        for table in (
            "order_intent_events",
            "paper_order_attempts",
            "paper_order_attempt_events",
            "paper_order_observations",
            "paper_fill_observations",
            "paper_position_snapshots",
            "paper_position_snapshot_items",
            "paper_position_reconciliations",
            "circuit_breaker_events",
        ):
            self.assertIn(f"CREATE TABLE {table}", sql)
            self.assertIn(f"CREATE TRIGGER {table}_append_only", sql)
            self.assertIn(f"CREATE TRIGGER {table}_no_truncate", sql)
        self.assertIn("CREATE TRIGGER order_intents_append_only", sql)
        self.assertIn("record_hash VARCHAR(64) NOT NULL", sql)
        self.assertIn(
            "FOREIGN KEY(observed_snapshot_id, portfolio_id) REFERENCES "
            "paper_position_snapshots (id, portfolio_id) ON DELETE RESTRICT",
            sql,
        )
        self.assertNotIn("DROP TABLE", sql)

    def test_migration_is_explicitly_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location("m2_migration", MIGRATION)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_worker_recovery_upgrade_adds_atomic_entry_guards(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(config, "0003_m2_paper_execution_journal:head", sql=True)
        sql = output.getvalue()
        self.assertIn("CREATE UNIQUE INDEX uq_order_intents_one_entry_per_plan", sql)
        self.assertIn("WHERE purpose = 'ENTRY'", sql)
        self.assertIn("CREATE INDEX ix_trade_plans_paper_entry_claim", sql)
        self.assertIn("CREATE INDEX ix_order_intents_entry_recovery", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_worker_recovery_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location("m2_recovery_migration", RECOVERY_MIGRATION)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_workflow_upgrade_adds_append_only_dispatch_and_read_models(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(config, "0004_m2_worker_recovery:head", sql=True)
        sql = output.getvalue()
        for table in (
            "paper_dispatches",
            "paper_account_observations",
            "paper_execution_events",
            "paper_execution_reviews",
            "paper_reconciliation_reports",
        ):
            self.assertIn(f"CREATE TABLE {table}", sql)
            self.assertIn(f"CREATE TRIGGER {table}_append_only", sql)
            self.assertIn(f"CREATE TRIGGER {table}_no_truncate", sql)
        self.assertIn("CANCEL_PENDING", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_workflow_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location("m2_workflow_migration", WORKFLOW_MIGRATION)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_unattended_checkpoint_upgrade_is_append_only_and_correlated(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(config, "0005_m2_paper_workflow_journal:head", sql=True)
        sql = output.getvalue()
        self.assertIn("CREATE TABLE paper_broker_checkpoints", sql)
        self.assertIn("paper_broker_checkpoints_append_only", sql)
        self.assertIn("paper_broker_checkpoints_no_truncate", sql)
        self.assertIn("FOREIGN KEY(position_snapshot_id, portfolio_id)", sql)
        self.assertIn("broker = 'ALPACA_PAPER'", sql)
        self.assertIn("open_order_client_ids JSONB NOT NULL", sql)
        self.assertIn("open_orders_complete BOOLEAN NOT NULL", sql)
        self.assertIn("recent_order_client_ids JSONB NOT NULL", sql)
        self.assertIn("recent_orders_complete BOOLEAN NOT NULL", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_unattended_checkpoint_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "m2_checkpoint_migration", CHECKPOINT_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_paper_exit_upgrade_adds_append_only_transition_and_dispatch_journals(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(config, "0006_m2_unattended_checkpoint:head", sql=True)
        sql = output.getvalue()
        for table in (
            "paper_exit_events",
            "paper_exit_commands",
            "paper_exit_actions",
            "paper_exit_dispatches",
        ):
            self.assertIn(f"CREATE TABLE {table}", sql)
            self.assertIn(f"CREATE TRIGGER {table}_append_only", sql)
            self.assertIn(f"CREATE TRIGGER {table}_no_truncate", sql)
        self.assertIn("previous_exit_hash VARCHAR(64)", sql)
        self.assertIn("transition_hash VARCHAR(64) NOT NULL", sql)
        self.assertIn("action_hashes JSONB NOT NULL", sql)
        self.assertIn("exit_action_id UUID NOT NULL", sql)
        self.assertIn("required_protective_release_quantity INTEGER NOT NULL", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_paper_exit_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location("m2_exit_migration", EXIT_MIGRATION)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_known_recent_order_checkpoint_binding_is_additive_and_fail_closed(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(config, "0007_m2_paper_exit_journal:head", sql=True)
        sql = output.getvalue()
        self.assertIn("known_terminal_recent_order_client_ids JSONB", sql)
        self.assertIn("known_terminal_recent_orders_complete BOOLEAN", sql)
        self.assertIn("known_terminal_recent_orders_snapshot_hash VARCHAR(64)", sql)
        self.assertIn("known_terminal_recent_orders_observed_after TIMESTAMP", sql)
        self.assertIn("known_terminal_recent_orders_observed_through TIMESTAMP", sql)
        self.assertIn("CREATE FUNCTION paper_client_order_id_array_is_valid", sql)
        self.assertIn("count(DISTINCT item)", sql)
        self.assertIn(
            "paper_client_order_id_array_is_valid(known_terminal_recent_order_client_ids)",
            sql,
        )
        self.assertIn("known_terminal_recent_orders_snapshot_hash ~", sql)
        self.assertIn("recent_order_client_ids <@ known_terminal_recent_order_client_ids", sql)
        self.assertIn("NOT VALID", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_known_recent_order_checkpoint_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "ps020_known_orders_migration", KNOWN_ORDERS_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_current_broker_order_semantics_are_durably_bound(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(config, "0008_ps020_known_recent_orders:head", sql=True)
        sql = output.getvalue()
        self.assertIn("CREATE FUNCTION paper_recent_order_semantics_are_valid", sql)
        self.assertIn("recent_order_semantic_snapshot JSONB", sql)
        self.assertIn("recent_order_semantic_snapshot_hash VARCHAR(64)", sql)
        self.assertIn("count(DISTINCT item ->> 'client_order_id')", sql)
        self.assertIn("count(DISTINCT item ->> 'broker_order_id')", sql)
        self.assertIn("NOT IN ('canceled', 'expired', 'filled', 'rejected', 'replaced')", sql)
        self.assertIn("ck_paper_checkpoint_recent_order_semantics", sql)
        self.assertIn("NOT VALID", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_current_broker_order_semantics_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "ps026_order_semantics_migration", ORDER_SEMANTICS_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_daily_bar_revisions_are_append_only_and_preserve_normalized_facts(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(config, "0009_ps026_order_semantics:head", sql=True)
        sql = output.getvalue()
        self.assertIn("CREATE TABLE daily_bar_revisions", sql)
        self.assertIn("instrument_id UUID NOT NULL", sql)
        self.assertIn("session_date DATE NOT NULL", sql)
        self.assertIn("provider VARCHAR(32) NOT NULL", sql)
        self.assertIn("adjustment_basis VARCHAR(64) NOT NULL", sql)
        self.assertIn("open NUMERIC(20, 8) NOT NULL", sql)
        self.assertIn("high NUMERIC(20, 8) NOT NULL", sql)
        self.assertIn("low NUMERIC(20, 8) NOT NULL", sql)
        self.assertIn("close NUMERIC(20, 8) NOT NULL", sql)
        self.assertIn("volume NUMERIC(24, 4) NOT NULL", sql)
        self.assertIn("provider_timestamp TIMESTAMP WITH TIME ZONE NOT NULL", sql)
        self.assertIn("raw_content_hash VARCHAR(64) NOT NULL", sql)
        self.assertIn("raw_payload_id UUID NOT NULL", sql)
        self.assertIn("observed_at TIMESTAMP WITH TIME ZONE NOT NULL", sql)
        self.assertIn("CONSTRAINT uq_daily_bar_revisions_identity_hash UNIQUE", sql)
        self.assertIn(
            "FOREIGN KEY(instrument_id) REFERENCES instruments (id) ON DELETE RESTRICT",
            sql,
        )
        self.assertIn(
            "FOREIGN KEY(raw_payload_id) REFERENCES raw_provider_payloads (id) ON DELETE RESTRICT",
            sql,
        )
        self.assertIn("CONSTRAINT ck_daily_bar_revisions_ohlcv CHECK", sql)
        self.assertIn("raw_content_hash ~ '^[0-9a-f]{64}$'", sql)
        self.assertIn("CREATE INDEX ix_daily_bar_revisions_identity_observed", sql)
        self.assertIn("CREATE TRIGGER daily_bar_revisions_append_only", sql)
        self.assertIn("CREATE TRIGGER daily_bar_revisions_no_truncate", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_daily_bar_revisions_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "ps038_daily_bar_revisions_migration", BAR_REVISIONS_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_champion_paper_portfolio_seed_is_idempotent_and_fail_closed(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0010_ps038_daily_bar_revisions:0011_seed_champion_portfolio",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("INSERT INTO portfolios", sql)
        self.assertIn("'b0ccd734-f782-5d79-9a8e-3240561b75c8'::uuid", sql)
        self.assertIn("'CHAMPION_PAPER', 'PAPER', 'ALPACA_PAPER', 'JOURNAL_FIRST'", sql)
        self.assertIn("'champion-v1', CURRENT_TIMESTAMP", sql)
        self.assertIn("ON CONFLICT (portfolio_key) DO NOTHING", sql)
        self.assertIn("IF NOT EXISTS", sql)
        self.assertIn("portfolio metadata conflicts with Paper policy", sql)
        self.assertNotIn("UPDATE portfolios", sql)
        self.assertNotIn("DELETE FROM portfolios", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_champion_paper_portfolio_seed_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "champion_paper_portfolio_seed_migration", PORTFOLIO_SEED_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_advisor_reports_are_append_only_and_execution_independent(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0011_seed_champion_portfolio:0012_advisor_reports",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("CREATE TABLE advisor_reports", sql)
        self.assertIn("uq_advisor_reports_session_model_prompt", sql)
        self.assertIn("CREATE TRIGGER advisor_reports_append_only", sql)
        self.assertIn("CREATE TRIGGER advisor_reports_no_truncate", sql)
        self.assertNotIn("order_intents", sql)
        self.assertNotIn("broker_orders", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_advisor_report_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "advisor_report_migration", ADVISOR_REPORT_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_ps_042_existing_unsubmitted_plans_are_audited_then_retired(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(config, "0012_advisor_reports:head", sql=True)
        sql = output.getvalue()
        self.assertIn("PAPER_TRADE_PLAN_CANCELED_PRE_PS042", sql)
        self.assertIn("PRE_PS042_EVIDENCE_NOT_DURABLE", sql)
        self.assertIn("INSERT INTO audit_events", sql)
        self.assertIn("UPDATE trade_plans plan", sql)
        self.assertIn("SET state = 'CANCELED'", sql)
        self.assertIn("plan.state = 'PUBLISHED_NO_SUBMISSION'", sql)
        self.assertIn("intent.purpose = 'ENTRY'", sql)
        self.assertNotIn("DELETE FROM", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_ps_042_retirement_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "pre_ps042_cancellation_migration", PRE_PS042_CANCELLATION_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_shadow_outcomes_are_append_only_and_fill_independent(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0013_cancel_pre_ps042_plans:0014_shadow_candidate_outcomes",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("CREATE TABLE shadow_candidate_outcomes", sql)
        self.assertIn("SIGNAL_CLOSE_MARK_TO_MARKET", sql)
        self.assertIn("horizon_sessions IN (1, 3, 5, 10)", sql)
        self.assertIn("source_bar_hashes JSONB NOT NULL", sql)
        self.assertIn("shadow_candidate_outcomes_append_only", sql)
        self.assertIn("shadow_candidate_outcomes_no_truncate", sql)
        self.assertNotIn("order_intents", sql)
        self.assertNotIn("fills", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_shadow_outcome_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "shadow_outcome_migration", SHADOW_OUTCOME_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_ps_044_three_slot_checkpoint_commitments_are_forward_only(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0014_shadow_candidate_outcomes:0015_three_slot_policy",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("known_open_order_semantic_snapshot JSONB", sql)
        self.assertIn("known_open_orders_complete BOOLEAN", sql)
        self.assertIn("known_open_orders_snapshot_hash VARCHAR(64)", sql)
        self.assertIn("portfolio_commitment_snapshot_hash VARCHAR(64)", sql)
        self.assertIn("ck_paper_checkpoint_three_slot_commitments", sql)
        self.assertIn("PAPER_TRADE_PLAN_CANCELED_PRE_THREE_SLOT_POLICY", sql)
        self.assertIn("champion-paper-3slot-v1", sql)
        self.assertNotIn("DELETE FROM", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_three_slot_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location("three_slot_migration", THREE_SLOT_MIGRATION)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_notification_outbox_has_append_only_delivery_evidence(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0015_three_slot_policy:0016_notification_outbox",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("CREATE TABLE notification_outbox", sql)
        self.assertIn("CREATE TABLE notification_delivery_events", sql)
        self.assertIn("notification_delivery_events_append_only", sql)
        self.assertIn("notification_delivery_events_no_truncate", sql)
        self.assertIn(
            "SMTP_SEND_STARTED",
            Path(ROOT / "src" / "swing_trading_assistant" / "notifier.py").read_text(),
        )
        self.assertNotIn("order_intents", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_notification_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "notification_migration", NOTIFICATION_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_universe_discovery_is_immutable_and_non_executable(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0016_notification_outbox:0017_universe_discovery",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("CREATE TABLE universe_discovery_runs", sql)
        self.assertIn("CREATE TABLE universe_nominations", sql)
        self.assertIn("universe_discovery_runs_append_only", sql)
        self.assertIn("universe_nominations_append_only", sql)
        self.assertIn("NOMINATED_PROFILE_AND_HISTORY_PENDING", sql)
        self.assertNotIn("order_intents", sql)
        self.assertNotIn("trade_plans", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_universe_discovery_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "universe_discovery_migration", UNIVERSE_DISCOVERY_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_universe_enrichment_is_immutable_and_non_executable(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0017_universe_discovery:0018_universe_enrichment",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("CREATE TABLE universe_nomination_assessments", sql)
        self.assertIn("universe_nomination_assessments_append_only", sql)
        self.assertIn("universe_nomination_assessments_no_truncate", sql)
        self.assertIn("executable = false", sql)
        self.assertNotIn("order_intents", sql)
        self.assertNotIn("trade_plans", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_universe_enrichment_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "universe_enrichment_migration", UNIVERSE_ENRICHMENT_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_strategy_governance_is_immutable_and_paper_only(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0018_universe_enrichment:0019_strategy_governance",
            sql=True,
        )
        sql = output.getvalue()
        for table in (
            "strategy_hypotheses",
            "strategy_trials",
            "strategy_parameter_sets",
            "paper_strategy_activation_events",
        ):
            self.assertIn(f"CREATE TABLE {table}", sql)
            self.assertIn(f"CREATE TRIGGER {table}_append_only", sql)
            self.assertIn(f"CREATE TRIGGER {table}_no_truncate", sql)
        self.assertIn("live_authority = false", sql)
        self.assertIn("executable = false", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_strategy_governance_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "strategy_governance_migration", STRATEGY_GOVERNANCE_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertLessEqual(len(module.revision), 32)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_three_slot_index_migration_removes_only_superseded_constraint(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0019_strategy_governance:0020_three_slot_index",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("DROP INDEX uq_trade_plans_one_champion_active", sql)
        self.assertIn("CREATE INDEX ix_trade_plans_champion_commitments", sql)
        self.assertIn("champion-paper-3slot-v1", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_three_slot_index_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "three_slot_index_migration", THREE_SLOT_INDEX_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertLessEqual(len(module.revision), 32)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_paper_capital_migration_retires_only_unsubmitted_plans(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0020_three_slot_index:0021_paper_capital_100k",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("PAPER_TRADE_PLAN_CANCELED_FOR_CAPITAL_REALIGNMENT", sql)
        self.assertIn("PAPER_CAPITAL_MANDATE_CHANGED_20000_TO_100000", sql)
        self.assertIn("replacement_strategy_version", sql)
        self.assertIn("intent.purpose = 'ENTRY'", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_paper_capital_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "paper_capital_migration", PAPER_CAPITAL_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertLessEqual(len(module.revision), 32)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_evaluation_envelope_migration_retires_only_1_2_1_unsubmitted_plans(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0021_paper_capital_100k:0022_evaluation_envelope",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("PAPER_TRADE_PLAN_CANCELED_FOR_EVALUATION_ENVELOPE_REPAIR", sql)
        self.assertIn("PORTFOLIO_SELECTION_MISSING_FROM_SIGNED_EVALUATION_ENVELOPE", sql)
        self.assertIn("strategy.version = '1.2.1'", sql)
        self.assertIn("'replacement_strategy_version', '1.2.2'", sql)
        self.assertIn("intent.purpose = 'ENTRY'", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_evaluation_envelope_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "evaluation_envelope_migration", EVALUATION_ENVELOPE_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertLessEqual(len(module.revision), 32)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()

    def test_paper_research_capacity_migration_is_audited_and_paper_only(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0022_evaluation_envelope:0023_paper_research_12slot",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("PAPER_TRADE_PLAN_CANCELED_FOR_RESEARCH_CAPACITY_POLICY", sql)
        self.assertIn("champion-paper-research-12-v1", sql)
        self.assertIn("'live_authority', false", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_dynamic_paper_universe_is_immutable_and_never_live_authorized(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0023_paper_research_12slot:0024_dynamic_paper_universe",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("CREATE TABLE paper_universe_releases", sql)
        self.assertIn("paper_universe_releases_append_only", sql)
        self.assertIn("live_authority = false", sql)
        self.assertIn("target_size = 100", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_new_paper_research_migrations_are_forward_only(self) -> None:
        for name, path in (
            ("paper_research_capacity", PAPER_RESEARCH_CAPACITY_MIGRATION),
            ("dynamic_paper_universe", DYNAMIC_PAPER_UNIVERSE_MIGRATION),
        ):
            spec = importlib.util.spec_from_file_location(name, path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertLessEqual(len(module.revision), 32)
            with self.assertRaisesRegex(RuntimeError, "forward-only"):
                module.downgrade()

    def test_paper_strategy_runtime_assessments_are_immutable_and_paper_only(self) -> None:
        output = io.StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        command.upgrade(
            config,
            "0024_dynamic_paper_universe:0025_paper_strategy_runtime",
            sql=True,
        )
        sql = output.getvalue()
        self.assertIn("CREATE TABLE paper_strategy_runtime_assessments", sql)
        self.assertIn("paper_strategy_runtime_assessments_append_only", sql)
        self.assertIn("paper_strategy_runtime_assessments_no_truncate", sql)
        self.assertIn("live_authority = false", sql)
        self.assertNotIn("DROP TABLE", sql)

    def test_paper_strategy_runtime_migration_is_forward_only(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "paper_strategy_runtime", PAPER_STRATEGY_RUNTIME_MIGRATION
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertLessEqual(len(module.revision), 32)
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            module.downgrade()


if __name__ == "__main__":
    unittest.main()
