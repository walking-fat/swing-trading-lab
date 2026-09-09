import tempfile
import unittest
from pathlib import Path

from scripts.check_local_env import load_env


class LocalEnvTest(unittest.TestCase):
    def test_load_env_handles_values_without_exposing_them(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("# comment\nKEY_ID=paper-key\nSECRET='paper-secret'\n")
            values = load_env(path)
        self.assertEqual(values, {"KEY_ID": "paper-key", "SECRET": "paper-secret"})

    def test_invalid_line_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("NOT_AN_ASSIGNMENT\n")
            with self.assertRaisesRegex(ValueError, "line 1"):
                load_env(path)
