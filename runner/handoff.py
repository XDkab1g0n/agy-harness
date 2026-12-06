"""Fresh-session handoff helper driving Antigravity ConversationService (pure stdlib)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

RUNNER_DIR = Path(__file__).resolve().parent
if str(RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNER_DIR))

from phase_runner import ConversationClient, read_bounded_state  # noqa: E402

DEFAULT_STATE_FILE = ".harness/state.md"
DEFAULT_TITLE = "Handoff: resume from state.md"
DEFAULT_MODEL = "pro"
DEFAULT_MAX_BYTES = 12000


def build_handoff_prompt(state_path: Path, state_text: str) -> str:
    """Compose a concise resume prompt from bounded state.md content."""
    return (
        f"Read `{state_path}` and continue the next step.\n\n"
        f"## State Snapshot\n{state_text}"
    )


def run_handoff(
    state_file: Path,
    title: str = DEFAULT_TITLE,
    model: str = DEFAULT_MODEL,
    max_bytes: int = DEFAULT_MAX_BYTES,
    project_id: str | None = None,
    client: ConversationClient | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Read bounded state.md and either preview or spawn a fresh Antigravity session."""
    resolved_state = state_file.resolve()
    state_text = read_bounded_state(resolved_state, max_bytes)
    if not state_text:
        raise FileNotFoundError(f"State file missing or empty: {resolved_state}")

    prompt_text = build_handoff_prompt(resolved_state, state_text)
    if dry_run:
        return {
            "dry_run": True,
            "state_file": str(resolved_state),
            "model": model,
            "title": title,
            "prompt_preview": prompt_text,
        }

    if client is None:
        raise ValueError("ConversationClient is required when dry_run=False")

    conv_id = client.create_conversation(
        title=title,
        model=model,
        tags=["agy-harness", "handoff"],
        prompt_text=prompt_text,
        project_id=project_id,
    )
    return {
        "dry_run": False,
        "conversation_id": conv_id,
        "state_file": str(resolved_state),
        "model": model,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for spawning a fresh handoff session from state.md."""
    parser = argparse.ArgumentParser(description="agy-harness Fresh-Session Handoff")
    parser.add_argument("--state", default=DEFAULT_STATE_FILE, help="Path to state.md")
    parser.add_argument("--title", default=DEFAULT_TITLE, help="New conversation title")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Model tier or ID")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="Max state bytes")
    parser.add_argument("--project-id", default=None, help="Override ANTIGRAVITY_PROJECT_ID")
    parser.add_argument("--ls-address", default=None, help="Override ANTIGRAVITY_LS_ADDRESS")
    parser.add_argument("--csrf-token", default=None, help="Override ANTIGRAVITY_CSRF_TOKEN")
    parser.add_argument("--dry-run", action="store_true", help="Preview prompt without creating session")
    args = parser.parse_args(argv)

    state_path = Path(args.state)
    project_id = args.project_id or os.environ.get("ANTIGRAVITY_PROJECT_ID") or None

    if args.dry_run:
        res = run_handoff(
            state_file=state_path,
            title=args.title,
            model=args.model,
            max_bytes=max(256, args.max_bytes),
            project_id=project_id,
            dry_run=True,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    ls_address = args.ls_address or os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf_token = args.csrf_token or os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not ls_address or not csrf_token:
        print(
            "Error: ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN are required unless --dry-run is set.",
            file=sys.stderr,
        )
        return 2

    client = ConversationClient(ls_address, csrf_token)
    res = run_handoff(
        state_file=state_path,
        title=args.title,
        model=args.model,
        max_bytes=max(256, args.max_bytes),
        project_id=project_id,
        client=client,
        dry_run=False,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
