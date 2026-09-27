from copy import deepcopy

import pytest

from scripts.check_component_inventory import unique_object, verify_overlay


def inventories():
    baseline = {
        "modules": {"worker.py": "a" * 64, "advisor.py": "b" * 64},
        "source": {"worker.py": "a" * 64, "advisor.py": "b" * 64},
        "scripts": {},
        "migrations": {"versions/0035.py": "c" * 64},
        "dependencies": [["sqlalchemy", "2.0.43"]],
    }
    changes = {
        "modules": {"worker.py": "d" * 64},
        "source": {"worker.py": "d" * 64},
        "scripts": {},
        "migrations": {"versions/0036.py": "e" * 64},
    }
    candidate = deepcopy(baseline)
    for section, updates in changes.items():
        candidate[section].update(updates)
    return baseline, candidate, changes


def test_preserves_component_specific_modules_and_adds_migration():
    assert verify_overlay(*inventories()) == {
        "modules": 1, "source": 1, "scripts": 0, "migrations": 1
    }


@pytest.mark.parametrize("section", ["modules", "source", "scripts", "migrations"])
def test_unreviewed_module_or_script_cannot_be_reverted_or_added(section):
    baseline, candidate, changes = inventories()
    candidate[section]["unreviewed.py"] = "f" * 64
    with pytest.raises(ValueError, match="drift"):
        verify_overlay(baseline, candidate, changes)


def test_missing_historical_migration_fails():
    baseline, candidate, changes = inventories()
    del candidate["migrations"]["versions/0035.py"]
    with pytest.raises(ValueError, match="drift"):
        verify_overlay(baseline, candidate, changes)


def test_installed_code_and_source_cannot_disagree_even_if_both_declared():
    baseline, candidate, changes = inventories()
    candidate["modules"]["worker.py"] = changes["modules"]["worker.py"] = "f" * 64
    with pytest.raises(ValueError, match="Installed application"):
        verify_overlay(baseline, candidate, changes)


def test_dependencies_cannot_change_in_source_only_overlay():
    baseline, candidate, changes = inventories()
    candidate["dependencies"] = [["sqlalchemy", "2.0.44"]]
    with pytest.raises(ValueError, match="dependency drift"):
        verify_overlay(baseline, candidate, changes)


@pytest.mark.parametrize("path", ["../worker.py", "/worker.py", "a/../worker.py"])
def test_rejects_unsafe_change_paths(path):
    baseline, candidate, changes = inventories()
    changes["scripts"][path] = "f" * 64
    with pytest.raises(ValueError, match="Invalid inventory"):
        verify_overlay(baseline, candidate, changes)


def test_duplicate_json_keys_cannot_hide_drift():
    with pytest.raises(ValueError, match="Duplicate"):
        unique_object([("modules", {}), ("modules", {"worker.py": "f" * 64})])
