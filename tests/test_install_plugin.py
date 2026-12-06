"""Tests for scripts/install_plugin.py portable bundle installation."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from install_plugin import install_plugin, main  # noqa: E402


class TestInstallPlugin(unittest.TestCase):
    def test_install_bundles_runner_and_resolves_skill_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "agy-harness"
            installed = install_plugin(target=target)
            self.assertEqual(installed, target)

            self.assertTrue((target / "plugin.json").is_file())
            self.assertTrue((target / "runner" / "handoff.py").is_file())
            self.assertTrue((target / "runner" / "phase_runner.py").is_file())

            resolved_prefix = target.resolve().as_posix()
            for skill_name in ("iso", "handoff", "relay"):
                skill_text = (target / "skills" / skill_name / "SKILL.md").read_text(
                    encoding="utf-8"
                )
                self.assertIn(resolved_prefix, skill_text)
                self.assertNotIn("~/", skill_text)
                self.assertNotIn("scratch/agy-harness", skill_text)

    def test_uninstall_removes_installed_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "agy-harness"
            install_plugin(target=target)
            self.assertTrue(target.exists())

            rc = main(["--target", str(target), "--uninstall"])
            self.assertEqual(rc, 0)
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
