from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_ps_034_container_release_assets_and_nonroot_cache_policy() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    compose = (ROOT / "compose.yaml").read_text()

    assert "COPY pyproject.toml README.md Dockerfile compose.yaml ./" in dockerfile
    assert "COPY docs ./docs" in dockerfile
    assert '["python", "-m", "pytest", "-p", "no:cacheprovider"]' in compose
    assert "python -m ruff check --no-cache ." in compose
    assert "python -m mypy --cache-dir=/tmp/mypy-cache" in compose
