"""Idempotent installer/syncer for the agy-harness Antigravity global plugin."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_PLUGIN_DIR = REPO_ROOT / "plugins" / "agy-harness"
SOURCE_RUNNER_DIR = REPO_ROOT / "runner"
BUNDLED_RUNNER_FILES = ("handoff.py", "phase_runner.py")
PORTABLE_PLUGIN_PREFIX = "~/.gemini/config/plugins/agy-harness"
DEFAULT_TARGET_DIR = Path.home() / ".gemini" / "config" / "plugins" / "agy-harness"


def _is_link_or_junction(path: Path) -> bool:
    """Detect symlinks or Windows directory junctions."""
    if path.is_symlink():
        return True
    try:
        return bool(os.lstat(path).st_reparse_tag)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return False


def remove_existing_target(target: Path) -> None:
    """Remove an existing junction, symlink, file, or directory safely."""
    if not target.exists() and not _is_link_or_junction(target):
        return
    if _is_link_or_junction(target):
        try:
            target.unlink()
        except OSError:
            os.rmdir(target)
    elif target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()


def install_plugin(
    source: Path = SOURCE_PLUGIN_DIR,
    target: Path = DEFAULT_TARGET_DIR,
    runner_source: Path | None = SOURCE_RUNNER_DIR,
) -> Path:
    """Copy the plugin bundle into target, bundle runner scripts, and resolve skill paths."""
    if not source.is_dir():
        raise FileNotFoundError(f"Source plugin directory not found: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    remove_existing_target(target)
    shutil.copytree(
        source,
        target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    if runner_source is not None and runner_source.is_dir():
        target_runner_dir = target / "runner"
        target_runner_dir.mkdir(parents=True, exist_ok=True)
        for filename in BUNDLED_RUNNER_FILES:
            src_file = runner_source / filename
            if src_file.is_file():
                shutil.copy2(src_file, target_runner_dir / filename)

    resolved_prefix = target.resolve().as_posix()
    skills_dir = target / "skills"
    if skills_dir.is_dir():
        for skill_md in skills_dir.glob("*/SKILL.md"):
            content = skill_md.read_text(encoding="utf-8")
            if PORTABLE_PLUGIN_PREFIX in content:
                skill_md.write_text(
                    content.replace(PORTABLE_PLUGIN_PREFIX, resolved_prefix),
                    encoding="utf-8",
                )

    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or uninstall agy-harness global plugin")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed global plugin")
    parser.add_argument("--target", type=Path, default=DEFAULT_TARGET_DIR, help="Override install dir")
    args = parser.parse_args(argv)

    if args.uninstall:
        remove_existing_target(args.target)
        print(f"Uninstalled: {args.target}")
        return 0

    installed = install_plugin(SOURCE_PLUGIN_DIR, args.target)
    print(f"Installed agy-harness to: {installed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
