from __future__ import annotations

from pathlib import Path

import pytest

from scripts.configure_alpha_vantage import update_env_file


def test_update_env_file_adds_and_replaces_secret_without_changing_other_lines(
    tmp_path: Path,
) -> None:
    target = tmp_path / ".env"
    target.write_text("APP_ENV=paper\nALPHA_VANTAGE_API_KEY=old\nOTHER=value\n")

    update_env_file(target, "new-secret")

    assert target.read_text() == ("APP_ENV=paper\nALPHA_VANTAGE_API_KEY=new-secret\nOTHER=value\n")
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("value", ["", "  ", "secret\nsecond"])
def test_update_env_file_rejects_invalid_secret(tmp_path: Path, value: str) -> None:
    with pytest.raises(ValueError):
        update_env_file(tmp_path / ".env", value)
