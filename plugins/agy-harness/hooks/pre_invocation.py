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
    parse_transcript,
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
    metrics = parse_transcript(transcript_path)
    prev_state = load_state(conversation_id, plugin_data)
    decision = evaluate_guard(metrics, invocation_num, config, prev_state)

    if decision.state_changed and conversation_id:
        save_state(conversation_id, decision.next_state, plugin_data)

    return build_hook_response(decision)


def main() -> int:
    """Read PreInvocation JSON from stdin, emit response JSON, fail open on any error."""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        response = run_hook(payload)
        sys.stdout.write(json.dumps(response, ensure_ascii=False))
    except Exception:
        sys.stdout.write("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
