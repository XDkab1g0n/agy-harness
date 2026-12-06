"""Cross-session Phase Runner driving Antigravity ConversationService (pure stdlib)."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request

DEFAULT_STATE_FILE = ".harness/state.md"
DEFAULT_MAX_STATE_BYTES = 12000
DEFAULT_POLL_INTERVAL_SEC = 3.0
DEFAULT_TIMEOUT_SEC = 300.0
DEFAULT_MAX_RETRIES = 1
FAILURE_TAIL_LINES = 40


@dataclass(frozen=True)
class PhaseSpec:
    """Validated specification for a single isolated execution phase."""

    name: str
    prompt: str
    model: str = "flash"
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    verify_cmd: str | None = None
    max_retries: int = DEFAULT_MAX_RETRIES


@dataclass(frozen=True)
class PlanSpec:
    """Validated multi-phase execution plan."""

    project_id: str | None
    state_file: Path
    max_state_bytes: int
    poll_interval_sec: float
    phases: list[PhaseSpec]


def load_plan(plan_path: str | Path) -> PlanSpec:
    """Load and validate a phase runner JSON plan."""
    path = Path(plan_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Plan must be a JSON object")

    raw_phases = raw.get("phases")
    if not isinstance(raw_phases, list) or not raw_phases:
        raise ValueError("Plan 'phases' must be a non-empty list")

    phases: list[PhaseSpec] = []
    for idx, item in enumerate(raw_phases):
        if not isinstance(item, dict):
            raise ValueError(f"Phase at index {idx} must be an object")
        name = str(item.get("name") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if not name or not prompt:
            raise ValueError(f"Phase at index {idx} requires non-empty 'name' and 'prompt'")
        phases.append(
            PhaseSpec(
                name=name,
                prompt=prompt,
                model=str(item.get("model") or "flash"),
                timeout_sec=float(item.get("timeout_sec") or DEFAULT_TIMEOUT_SEC),
                verify_cmd=str(item["verify_cmd"]).strip() if item.get("verify_cmd") else None,
                max_retries=max(0, int(item.get("max_retries", DEFAULT_MAX_RETRIES))),
            )
        )

    state_rel = str(raw.get("state_file") or DEFAULT_STATE_FILE)
    state_file = Path(state_rel)
    if not state_file.is_absolute():
        state_file = path.resolve().parent / state_file

    project_id = raw.get("project_id") or os.environ.get("ANTIGRAVITY_PROJECT_ID") or None
    return PlanSpec(
        project_id=str(project_id) if project_id else None,
        state_file=state_file,
        max_state_bytes=max(256, int(raw.get("max_state_bytes") or DEFAULT_MAX_STATE_BYTES)),
        poll_interval_sec=max(0.2, float(raw.get("poll_interval_sec") or DEFAULT_POLL_INTERVAL_SEC)),
        phases=phases,
    )


def read_bounded_state(state_file: Path, max_bytes: int) -> str:
    """Read state.md up to max_bytes (UTF-8 safe truncation keeping the tail/header)."""
    if not state_file.is_file():
        return ""
    data = state_file.read_bytes()
    if len(data) <= max_bytes:
        return data.decode("utf-8", errors="replace").strip()
    truncated = data[-max_bytes:].decode("utf-8", errors="replace").strip()
    return f"[...truncated older state to {max_bytes}B...]\n{truncated}"


def build_phase_prompt(
    phase: PhaseSpec,
    state_file: Path,
    prior_state: str,
    failure_tail: str | None = None,
) -> str:
    """Compose a clean, high-signal prompt for a fresh conversation session."""
    sections = [
        f"## Phase: {phase.name}",
        phase.prompt,
    ]
    if prior_state:
        sections.append(f"## Prior State ({state_file})\n{prior_state}")
    if failure_tail:
        sections.append(
            "## Verification Failure Tail (fix root cause)\n"
            f"```text\n{failure_tail}\n```"
        )
    sections.append(
        "## Handoff Requirement\n"
        f"Before ending, update `{state_file}` with a concise structured handoff "
        "(completed work, verified facts, touched files, next step)."
    )
    return "\n\n".join(sections)


def _tail_lines(text: str, max_lines: int = FAILURE_TAIL_LINES) -> str:
    lines = [ln for ln in text.splitlines()]
    if len(lines) <= max_lines:
        return "\n".join(lines).strip()
    return "\n".join(lines[-max_lines:]).strip()


class ConversationClient:
    """Minimal Connect HTTP+JSON client for Antigravity ConversationService."""

    def __init__(self, ls_address: str, csrf_token: str) -> None:
        self.base_url = f"http://{ls_address.rstrip('/')}/product.v1.ConversationService"
        self.csrf_token = csrf_token

    def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST a JSON payload to a ConversationService RPC method."""
        url = f"{self.base_url}/{method}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"ConversationService.{method} HTTP {exc.code}: {err_body}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"ConversationService.{method} connection error: {exc.reason}") from exc

    def create_conversation(
        self,
        title: str,
        model: str,
        tags: list[str],
        prompt_text: str,
        project_id: str | None = None,
    ) -> str:
        """Create a fresh conversation with an initial prompt and return its ID."""
        payload: dict[str, Any] = {
            "title": title,
            "model": model,
            "tags": tags,
            "prompt": [{"text": prompt_text}],
        }
        if project_id:
            payload["projectId"] = project_id
        res = self.call("CreateConversation", payload)
        conv = res.get("conversation") or {}
        conv_id = conv.get("id")
        if not conv_id:
            raise RuntimeError(f"CreateConversation missing conversation.id: {res}")
        return str(conv_id)

    def get_run_state(self, conversation_id: str) -> str:
        """Fetch current runState for a conversation."""
        res = self.call("GetConversation", {"conversationId": conversation_id})
        state = res.get("state") or {}
        return str(state.get("runState") or "")


def wait_for_idle(
    client: ConversationClient,
    conversation_id: str,
    timeout_sec: float,
    poll_interval_sec: float,
) -> str:
    """Poll GetConversation until RUN_STATE_IDLE or abort on cancelling/timeout."""
    deadline = time.monotonic() + timeout_sec
    while True:
        run_state = client.get_run_state(conversation_id)
        if run_state == "RUN_STATE_IDLE":
            return run_state
        if run_state == "RUN_STATE_CANCELLING":
            raise RuntimeError(f"Conversation {conversation_id} was cancelled ({run_state})")
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Conversation {conversation_id} timed out after {timeout_sec}s (state={run_state})"
            )
        time.sleep(poll_interval_sec)


def run_verify(verify_cmd: str, cwd: Path) -> tuple[int, str]:
    """Run local deterministic verification command without consuming LLM tokens."""
    proc = subprocess.run(
        verify_cmd,
        shell=True,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
    return proc.returncode, _tail_lines(combined)


def execute_plan(
    plan: PlanSpec,
    client: ConversationClient | None,
    dry_run: bool = False,
    work_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Execute all phases sequentially with fresh sessions and bounded state handoffs."""
    plan.state_file.parent.mkdir(parents=True, exist_ok=True)
    cwd = work_dir or plan.state_file.parent.parent
    summary: list[dict[str, Any]] = []

    for idx, phase in enumerate(plan.phases, start=1):
        prior_state = read_bounded_state(plan.state_file, plan.max_state_bytes)
        if dry_run:
            prompt = build_phase_prompt(phase, plan.state_file, prior_state)
            summary.append(
                {
                    "phase": phase.name,
                    "index": idx,
                    "model": phase.model,
                    "verify_cmd": phase.verify_cmd,
                    "prompt_chars": len(prompt),
                    "state_bytes": len(prior_state.encode("utf-8")),
                    "prompt_preview": prompt,
                }
            )
            continue

        if client is None:
            raise ValueError("ConversationClient is required when dry_run=False")

        failure_tail: str | None = None
        attempts = phase.max_retries + 1
        passed = False
        conv_ids: list[str] = []

        for attempt in range(1, attempts + 1):
            prior_state = read_bounded_state(plan.state_file, plan.max_state_bytes)
            prompt = build_phase_prompt(phase, plan.state_file, prior_state, failure_tail)
            title = f"[harness:{phase.name}] attempt {attempt}"
            conv_id = client.create_conversation(
                title=title,
                model=phase.model,
                tags=["agy-harness", phase.name],
                prompt_text=prompt,
                project_id=plan.project_id,
            )
            conv_ids.append(conv_id)
            wait_for_idle(client, conv_id, phase.timeout_sec, plan.poll_interval_sec)

            if not phase.verify_cmd:
                passed = True
                break

            rc, tail = run_verify(phase.verify_cmd, cwd)
            if rc == 0:
                passed = True
                break
            failure_tail = f"exit_code={rc}\n{tail}".strip()

        if not passed:
            raise RuntimeError(
                f"Phase '{phase.name}' failed verify_cmd after {attempts} attempt(s): {failure_tail}"
            )

        summary.append(
            {
                "phase": phase.name,
                "index": idx,
                "status": "passed",
                "conversations": conv_ids,
            }
        )

    return summary


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for cross-session phase runner."""
    parser = argparse.ArgumentParser(description="agy-harness Cross-Session Phase Runner")
    parser.add_argument("--plan", required=True, help="Path to plan JSON file")
    parser.add_argument("--dry-run", action="store_true", help="Validate plan and preview prompts")
    parser.add_argument("--ls-address", default=None, help="Override ANTIGRAVITY_LS_ADDRESS")
    parser.add_argument("--csrf-token", default=None, help="Override ANTIGRAVITY_CSRF_TOKEN")
    args = parser.parse_args(argv)

    plan = load_plan(args.plan)
    if args.dry_run:
        results = execute_plan(plan, client=None, dry_run=True)
        print(json.dumps({"dry_run": True, "state_file": str(plan.state_file), "phases": results}, ensure_ascii=False, indent=2))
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
    results = execute_plan(plan, client=client, dry_run=False)
    print(json.dumps({"dry_run": False, "phases": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
