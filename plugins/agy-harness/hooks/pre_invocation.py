"""Antigravity PreInvocation hook entrypoint (fail-open, zero-dependency stdlib)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

HOOKS_DIR = Path(__file__).resolve().parent
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

from meter_core import (  # noqa: E402
    build_hook_response,
    evaluate_guard,
    load_config,
    load_state,
    parse_transcript_incremental,
    save_state,
)


def run_hook(payload: dict) -> dict:
    """Evaluate a PreInvocation payload and return the hook JSON response."""
    transcript_path = str(payload.get("transcriptPath") or "")
    conversation_id = str(payload.get("conversationId") or "")
    try:
        invocation_num = int(payload.get("invocationNum") or 1)
    except (TypeError, ValueError):
        invocation_num = 1

    plugin_data = os.environ.get("PLUGIN_DATA") or None
    config = load_config(plugin_data)
    prev_state = load_state(conversation_id, plugin_data)
    prev_cursor = prev_state.get("transcript_cursor")
    metrics, next_cursor = parse_transcript_incremental(transcript_path, prev_cursor)
    decision = evaluate_guard(metrics, invocation_num, config, prev_state)

    state_to_save = dict(decision.next_state)
    if next_cursor is not None:
        state_to_save["transcript_cursor"] = next_cursor
    cursor_changed = next_cursor != prev_cursor
    if conversation_id and (decision.state_changed or cursor_changed):
        save_state(conversation_id, state_to_save, plugin_data)

    return build_hook_response(
        decision,
        emit_user_markdown=bool(config.get("emit_user_markdown", False)),
    )


def _read_stdin_utf8() -> str:
    if hasattr(sys.stdin, "buffer"):
        return sys.stdin.buffer.read().decode("utf-8", errors="replace")
    return sys.stdin.read()


def _write_stdout_json_utf8(payload: dict) -> None:
    encoded = json.dumps(payload, ensure_ascii=True)
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(encoded.encode("utf-8"))
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(encoded)
        sys.stdout.flush()


def main() -> int:
    """Read PreInvocation JSON from stdin, emit ASCII-safe UTF-8 JSON, fail open on any error."""
    try:
        raw = _read_stdin_utf8()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        response = run_hook(payload)
        _write_stdout_json_utf8(response)
    except Exception:
        _write_stdout_json_utf8({})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
