from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "docs" / "10-paper-safety-scenario-catalog.md"


def _scenario_rows() -> tuple[tuple[str, str, str], ...]:
    rows: list[tuple[str, str, str]] = []
    for line in CATALOG.read_text().splitlines():
        if not re.match(r"^\| PS-\d{3} \|", line):
            continue
        columns = tuple(column.strip() for column in line.strip("|").split("|"))
        assert len(columns) == 5
        rows.append((columns[0], columns[1], columns[4]))
    return tuple(rows)


def test_safety_scenario_ids_are_unique_and_sequential() -> None:
    rows = _scenario_rows()
    identifiers = tuple(row[0] for row in rows)
    assert identifiers == tuple(
        f"PS-{index:03d}" for index in range(1, len(identifiers) + 1)
    )


def test_every_p0_scenario_names_existing_automated_coverage() -> None:
    for identifier, severity, coverage in _scenario_rows():
        if severity != "P0":
            continue
        assert "Pending" not in coverage, identifier
        references = re.findall(r"`(tests/[^`]+)`", coverage)
        assert references, identifier
        for reference in references:
            path, *node_parts = reference.split("::")
            target = ROOT / path
            assert target.is_file(), f"{identifier}: {path}"
            source = target.read_text()
            for index, node in enumerate(node_parts):
                declaration = "class" if index < len(node_parts) - 1 else "def"
                assert re.search(
                    rf"^\s*{declaration}\s+{re.escape(node)}\b", source, re.MULTILINE
                ), f"{identifier}: missing {reference}"


def test_readme_keeps_the_scenario_catalog_discoverable() -> None:
    assert "docs/10-paper-safety-scenario-catalog.md" in (ROOT / "README.md").read_text()
