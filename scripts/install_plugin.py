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
IGNORED_PATTERNS = ("__pycache__", "*.pyc", "*.pyo")


def _is_ignored_name(name: str) -> bool:
    return name == "__pycache__" or name.endswith((".pyc", ".pyo"))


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


def _sync_directory_contents(
    source: Path,
    target: Path,
    runner_source: Path | None,
) -> None:
    """Sync source and bundled runner files into target in-place and prune stale paths."""
    expected_dirs: set[Path] = set()
    expected_files: set[Path] = set()

    for root, dirs, files in os.walk(source):
        dirs[:] = [d for d in dirs if not _is_ignored_name(d)]
        rel_root = Path(root).relative_to(source)
        if rel_root != Path("."):
            expected_dirs.add(rel_root)
        for fname in files:
            if not _is_ignored_name(fname):
                expected_files.add(rel_root / fname)

    bundled_runners: list[str] = []
    if runner_source is not None and runner_source.is_dir():
        bundled_runners = [
            name for name in BUNDLED_RUNNER_FILES if (runner_source / name).is_file()
        ]
        if bundled_runners:
            expected_dirs.add(Path("runner"))
            for filename in bundled_runners:
                expected_files.add(Path("runner") / filename)

    # Prune stale entries first (preserving directories that remain in expected_dirs so
    # active processes such as running sidecars holding a directory CWD are not disrupted).
    for root, dirs, files in os.walk(target, topdown=False):
        rel_root = Path(root).relative_to(target)
        for fname in files:
            rel_file = rel_root / fname
            if rel_file not in expected_files:
                try:
                    (Path(root) / fname).unlink()
                except OSError:
                    if not (_is_ignored_name(fname) or "__pycache__" in rel_file.parts):
                        raise
        for dname in dirs:
            rel_dir = rel_root / dname
            dir_path = Path(root) / dname
            if _is_link_or_junction(dir_path) or rel_dir not in expected_dirs:
                try:
                    remove_existing_target(dir_path) if _is_link_or_junction(dir_path) else dir_path.rmdir()
                except OSError:
                    if not _is_ignored_name(dname):
                        raise

    shutil.copytree(
        source,
        target,
        ignore=shutil.ignore_patterns(*IGNORED_PATTERNS),
        dirs_exist_ok=True,
    )

    if bundled_runners and runner_source is not None:
        target_runner_dir = target / "runner"
        target_runner_dir.mkdir(parents=True, exist_ok=True)
        for filename in bundled_runners:
            shutil.copy2(runner_source / filename, target_runner_dir / filename)


def install_plugin(
    source: Path = SOURCE_PLUGIN_DIR,
    target: Path = DEFAULT_TARGET_DIR,
    runner_source: Path | None = SOURCE_RUNNER_DIR,
) -> Path:
    """Copy the plugin bundle into target in-place, bundle runner scripts, and resolve skill paths."""
    if not source.is_dir():
        raise FileNotFoundError(f"Source plugin directory not found: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if _is_link_or_junction(target) or (target.exists() and not target.is_dir()):
        remove_existing_target(target)
    target.mkdir(parents=True, exist_ok=True)

    _sync_directory_contents(source, target, runner_source)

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
