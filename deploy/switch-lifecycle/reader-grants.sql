-- Create the login/password securely first; this file contains no credentials.
ALTER ROLE swing_ui_reader NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
ALTER ROLE swing_ui_reader SET default_transaction_read_only = on;
ALTER ROLE swing_ui_reader SET statement_timeout = '5s';
GRANT CONNECT ON DATABASE swing TO swing_ui_reader;
GRANT USAGE ON SCHEMA public TO swing_ui_reader;
GRANT SELECT ON
  alembic_version, portfolios, instruments,
  paper_broker_checkpoints, paper_account_observations,
  paper_position_snapshots, paper_position_snapshot_items,
  signals, trade_plans, paper_exit_events, order_intents, order_intent_events, paper_order_attempts,
  paper_order_observations, paper_fill_observations,
  advisor_reports, circuit_breaker_events,
  paper_universe_releases, paper_strategy_activation_events,
  paper_strategy_runtime_assessments, strategy_versions, strategy_parameter_sets,
  strategy_evaluations, market_sessions, daily_bars, daily_bar_revisions, raw_provider_payloads
TO swing_ui_reader;
