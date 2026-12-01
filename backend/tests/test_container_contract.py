import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_ps_034_container_release_assets_and_nonroot_cache_policy() -> None:
    dockerfile = (ROOT / "backend/Dockerfile").read_text()
    compose = (ROOT / "compose.yaml").read_text()

    assert "COPY backend/ ./" in dockerfile
    assert "WORKDIR /app/backend" in dockerfile
    assert "dockerfile: backend/Dockerfile" in compose
    assert (ROOT / "backend/docs/10-paper-safety-scenario-catalog.md").is_file()
    assert "COPY deploy /app/deploy" in dockerfile
    assert (ROOT / "backend/config/core-universe-tech-v1.json").is_file()
    assert '["python", "-m", "pytest", "-p", "no:cacheprovider"]' in compose
    assert "python -m ruff check --no-cache ." in compose
    assert "python -m mypy --cache-dir=/tmp/mypy-cache" in compose

    dockerignore = (ROOT / ".dockerignore").read_text().splitlines()
    gitignore = (ROOT / ".gitignore").read_text().splitlines()
    for excluded in (".env.*", "backups", "*.dump"):
        assert excluded in dockerignore
    for excluded in ("backups/", "*.dump"):
        assert excluded in gitignore


def test_ps_041_worker_has_a_process_restart_contract() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    worker = compose.split("  worker:\n", maxsplit=1)[1].split("\n  test:\n", maxsplit=1)[0]

    assert 'command: ["python", "-m", "swing_trading_assistant.worker"]' in worker
    assert "restart: unless-stopped" in worker


def test_ps_041_postgres_has_a_process_restart_contract() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    postgres = compose.split("  postgres:\n", maxsplit=1)[1].split("\n  migrate:\n", maxsplit=1)[0]

    assert "restart: unless-stopped" in postgres


def test_long_running_container_logs_are_bounded() -> None:
    compose = (ROOT / "compose.yaml").read_text()

    assert "x-default-logging: &default-logging" in compose
    assert 'max-size: "10m"' in compose
    assert 'max-file: "3"' in compose
    for service in (
        "postgres", "api", "worker", "planner", "advisor", "governor", "notifier",
        "integration-postgres",
    ):
        section = re.search(rf"^  {service}:\n(.*?)(?=^  \S|^\S|\Z)", compose, re.M | re.S)
        assert section is not None
        assert "logging: *default-logging" in section.group(1), service


def test_governor_is_restartable_and_has_no_external_authority() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    governor = compose.split("  governor:\n", maxsplit=1)[1].split("\n  notifier:\n", maxsplit=1)[0]
    override = (ROOT / "compose.cloud-paper.yaml").read_text()
    cloud_governor = override.split("  governor:\n", maxsplit=1)[1].split(
        "\n  notifier:\n", maxsplit=1
    )[0]

    assert '["python", "-m", "swing_trading_assistant.governor"]' in governor
    assert 'STRATEGY_TRIAL_ENABLED: "false"' in governor
    assert 'MASSIVE_API_KEY: ""' in governor
    assert 'ALPACA_PAPER_API_KEY: ""' in governor
    assert 'OPENAI_API_KEY: ""' in governor
    assert 'PROVIDER_CONNECTIVITY_ENABLED: "false"' in governor
    assert 'PAPER_ORDER_SUBMISSION_ENABLED: "false"' in governor
    assert 'LIVE_EXECUTION_ENABLED: "false"' in governor
    assert "restart: unless-stopped" in governor
    assert 'STRATEGY_TRIAL_ENABLED: "true"' in cloud_governor


def test_planner_is_restartable_and_cannot_submit_orders_by_default() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    planner = compose.split("  planner:\n", maxsplit=1)[1].split("\n  test:\n", maxsplit=1)[0]

    assert '["python", "-m", "swing_trading_assistant.worker"]' in planner
    assert 'PROVIDER_CONNECTIVITY_ENABLED: "false"' in planner
    assert 'UNIVERSE_DISCOVERY_ENABLED: "false"' in planner
    assert 'PAPER_ORDER_SUBMISSION_ENABLED: "false"' in planner
    assert 'LIVE_EXECUTION_ENABLED: "false"' in planner
    assert "restart: unless-stopped" in planner


def test_cloud_planner_has_reads_enabled_but_every_execution_gate_disabled() -> None:
    override = (ROOT / "compose.cloud-paper.yaml").read_text()
    planner = override.split("  planner:\n", maxsplit=1)[1]

    assert 'PROVIDER_CONNECTIVITY_ENABLED: "true"' in planner
    assert 'UNIVERSE_DISCOVERY_ENABLED: "true"' in planner
    assert 'PAPER_ORDER_SUBMISSION_ENABLED: "false"' in planner
    assert 'LIVE_EXECUTION_ENABLED: "false"' in planner
    assert 'CORE_UNIVERSE_SYMBOLS: ""' in planner
    assert "CORE_UNIVERSE_MANIFEST: /app/backend/config/core-universe-tech-v1.json" in planner


def test_cloud_advisor_has_openai_only_and_no_execution_authority() -> None:
    base = (ROOT / "compose.yaml").read_text()
    advisor = base.split("  advisor:\n", maxsplit=1)[1].split("\n  test:\n", maxsplit=1)[0]
    override = (ROOT / "compose.cloud-paper.yaml").read_text()
    cloud_advisor = override.split("  advisor:\n", maxsplit=1)[1]

    assert '["python", "-m", "swing_trading_assistant.advisor"]' in advisor
    assert 'ADVISOR_ANALYSIS_ENABLED: "false"' in advisor
    assert 'ALPACA_PAPER_API_KEY: ""' in advisor
    assert 'ALPACA_PAPER_API_SECRET: ""' in advisor
    assert 'ALPHA_VANTAGE_API_KEY: ""' in advisor
    assert 'ADVISOR_ANALYSIS_ENABLED: "true"' in cloud_advisor
    assert 'OPENAI_RESEARCH_ENABLED: "true"' in cloud_advisor
    assert 'EVENT_CONTEXT_ENABLED: "true"' in cloud_advisor
    assert 'PROVIDER_CONNECTIVITY_ENABLED: "false"' in cloud_advisor
    assert 'PAPER_ORDER_SUBMISSION_ENABLED: "false"' in cloud_advisor
    assert 'LIVE_EXECUTION_ENABLED: "false"' in cloud_advisor


def test_cloud_advisor_pauses_paid_hypothesis_generation() -> None:
    """Ledger A-07/N-05: the parameter-hypothesis loop stays off until a signed experiment."""
    override = (ROOT / "compose.cloud-paper.yaml").read_text()
    cloud_advisor = override.split("  advisor:\n", maxsplit=1)[1].split(
        "\n  governor:\n", maxsplit=1
    )[0]

    assert 'STRATEGY_HYPOTHESIS_ENABLED: "false"' in cloud_advisor
    assert 'STRATEGY_HYPOTHESIS_ENABLED: "true"' not in override
    # The daily evidence report and weekly critique keep running.
    assert 'ADVISOR_ANALYSIS_ENABLED: "true"' in cloud_advisor
    assert 'OPENAI_RESEARCH_ENABLED: "true"' in cloud_advisor


def test_alpha_vantage_key_is_available_only_to_the_paper_worker() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    worker = compose.split("  worker:\n", maxsplit=1)[1].split("\n  planner:\n", maxsplit=1)[0]
    for service, next_service in (
        ("migrate", "api"),
        ("api", "worker"),
        ("planner", "advisor"),
        ("advisor", "governor"),
        ("governor", "notifier"),
        ("notifier", "test"),
    ):
        block = compose.split(f"  {service}:\n", maxsplit=1)[1].split(
            f"\n  {next_service}:\n", maxsplit=1
        )[0]
        assert 'ALPHA_VANTAGE_API_KEY: ""' in block
    assert "ALPHA_VANTAGE_API_KEY" not in worker


def test_service_credentials_are_minimized_by_role() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    migrate = compose.split("  migrate:\n", maxsplit=1)[1].split(
        "\n  api:\n", maxsplit=1
    )[0]
    worker = compose.split("  worker:\n", maxsplit=1)[1].split(
        "\n  planner:\n", maxsplit=1
    )[0]
    planner = compose.split("  planner:\n", maxsplit=1)[1].split(
        "\n  advisor:\n", maxsplit=1
    )[0]

    for credential in (
        "MASSIVE_API_KEY",
        "ALPHA_VANTAGE_API_KEY",
        "ALPACA_PAPER_API_KEY",
        "ALPACA_PAPER_API_SECRET",
        "OPENAI_API_KEY",
    ):
        assert f'{credential}: ""' in migrate
    assert 'OPENAI_API_KEY: ""' in worker
    assert 'OPENAI_API_KEY: ""' in planner


def test_anthropic_key_is_available_only_to_the_advisor() -> None:
    """W-16: the Anthropic key follows the OpenAI key's least-privilege rule."""
    compose = (ROOT / "compose.yaml").read_text()
    advisor = compose.split("  advisor:\n", maxsplit=1)[1].split("\n  governor:\n", maxsplit=1)[0]
    for service, next_service in (
        ("migrate", "api"),
        ("api", "worker"),
        ("worker", "planner"),
        ("planner", "advisor"),
        ("governor", "notifier"),
        ("notifier", "test"),
    ):
        block = compose.split(f"  {service}:\n", maxsplit=1)[1].split(
            f"\n  {next_service}:\n", maxsplit=1
        )[0]
        assert 'ANTHROPIC_API_KEY: ""' in block
    assert "ANTHROPIC_API_KEY" not in advisor


def test_host_healthcheck_uses_independent_root_email_alert_wrapper() -> None:
    service = (ROOT / "deploy/systemd/swing-healthcheck.service").read_text()
    assert "User=root" in service
    assert "UMask=0077" in service
    assert "Environment=PYTHONPATH=/opt/swing-trading-assistant/backend" in service
    assert "ExecStart=/usr/bin/python3 -m scripts.cloud_health_alert" in service
    assert "ReadWritePaths=/var/lib/swing-trading-assistant" in service


def test_w35_cloud_roles_have_the_capacity_check_memory_limits() -> None:
    """W-35: mem_limit (honoured by docker compose outside swarm); no CPU limits."""
    override = (ROOT / "compose.cloud-paper.yaml").read_text()
    expected = {"worker": "384m", "planner": "512m", "advisor": "384m", "governor": "768m",
                "api": None, "notifier": None}
    for service, limit in expected.items():
        section = re.search(rf"^  {service}:\n(.*?)(?=^  \S|^\S|\Z)", override, re.M | re.S)
        assert section is not None, service
        limits = re.findall(r"^    mem_limit: (\S+)$", section.group(1), re.M)
        assert limits == ([limit] if limit else []), service
    for unwanted in ("cpus:", "cpu_quota", "cpu_shares", "deploy:", "memswap_limit"):
        assert unwanted not in override
    base = (ROOT / "compose.yaml").read_text()
    assert "mem_limit" not in base  # postgres and the local stack stay unlimited
