"""Tests for scripts/install_plugin.py portable bundle installation."""

from __future__ import annotations

from pathlib import Path
import json
import subprocess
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

    def test_resync_succeeds_in_place_while_sidecar_holds_cwd_and_prunes_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "agy-harness"
            install_plugin(target=target)

            stale_dir = target / "obsolete_dir"
            stale_dir.mkdir(parents=True, exist_ok=True)
            stale_file = stale_dir / "old.txt"
            stale_file.write_text("stale", encoding="utf-8")

            sidecar_dir = target / "sidecars" / "meter"
            self.assertTrue(sidecar_dir.is_dir())
            (target / "plugin.json").write_text('{"version": "0.0.0"}', encoding="utf-8")

            # Hold CWD inside sidecars/meter (on Windows this locks the directory against rmdir)
            proc = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                cwd=str(sidecar_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                install_plugin(target=target)
                self.assertFalse(stale_file.exists())
                self.assertFalse(stale_dir.exists())
                expected_version = json.loads(
                    (
                        Path(__file__).resolve().parents[1]
                        / "plugins"
                        / "agy-harness"
                        / "plugin.json"
                    ).read_text(encoding="utf-8")
                )["version"]
                self.assertIn(expected_version, (target / "plugin.json").read_text(encoding="utf-8"))
                self.assertTrue((sidecar_dir / "server.py").is_file())
            finally:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
