"""Cross-session Phase Runner driving Antigravity ConversationService (pure stdlib)."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
from dataclasses import dataclass
import hashlib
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
DEFAULT_VERIFY_TIMEOUT_SEC = 120.0
DEFAULT_MAX_RETRIES = 1
FAILURE_TAIL_LINES = 40
VALID_VERIFY_SHELLS = ("default", "powershell", "cmd", "sh")


@dataclass(frozen=True)
class PhaseSpec:
    """Validated specification for a single isolated execution phase."""

    name: str
    prompt: str
    model: str = "flash"
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    verify_cmd: str | None = None
    max_retries: int = DEFAULT_MAX_RETRIES
    verify_timeout_sec: float = DEFAULT_VERIFY_TIMEOUT_SEC
    require_state_update: bool | None = None
    verify_shell: str | None = None

    @property
    def needs_state_update(self) -> bool:
        if self.require_state_update is not None:
            return self.require_state_update
        return not self.verify_cmd


@dataclass(frozen=True)
class PlanSpec:
    """Validated multi-phase execution plan."""

    project_id: str | None
    state_file: Path
    max_state_bytes: int
    poll_interval_sec: float
    phases: list[PhaseSpec]
    work_dir: Path


def load_plan(plan_path: str | Path, work_dir: Path | None = None) -> PlanSpec:
    """Load and validate a phase runner JSON plan."""
    path = Path(plan_path)
    plan_dir = path.resolve().parent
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
        raw_shell = item.get("verify_shell")
        verify_shell = (
            str(raw_shell).strip().lower()
            if raw_shell is not None and str(raw_shell).strip()
            else None
        )
        if verify_shell is not None and verify_shell not in VALID_VERIFY_SHELLS:
            raise ValueError(
                f"Phase at index {idx} has invalid verify_shell {verify_shell!r}; "
                f"expected one of {VALID_VERIFY_SHELLS}"
            )
        phases.append(
            PhaseSpec(
                name=name,
                prompt=prompt,
                model=str(item.get("model") or "flash"),
                timeout_sec=float(item.get("timeout_sec") or DEFAULT_TIMEOUT_SEC),
                verify_cmd=str(item["verify_cmd"]).strip() if item.get("verify_cmd") else None,
                max_retries=max(0, int(item.get("max_retries", DEFAULT_MAX_RETRIES))),
                verify_timeout_sec=max(
                    1.0,
                    float(item.get("verify_timeout_sec") or DEFAULT_VERIFY_TIMEOUT_SEC),
                ),
                require_state_update=(
                    bool(item["require_state_update"])
                    if "require_state_update" in item and item["require_state_update"] is not None
                    else None
                ),
                verify_shell=verify_shell,
            )
        )

    raw_work_dir = raw.get("work_dir")
    if work_dir is not None:
        resolved_work_dir = work_dir.resolve()
    elif raw_work_dir:
        wd = Path(str(raw_work_dir))
        resolved_work_dir = wd.resolve() if wd.is_absolute() else (plan_dir / wd).resolve()
    elif plan_dir.name == ".harness":
        resolved_work_dir = plan_dir.parent.resolve()
    else:
        resolved_work_dir = Path.cwd().resolve()

    state_rel = str(raw.get("state_file") or DEFAULT_STATE_FILE)
    state_file = Path(state_rel)
    if not state_file.is_absolute():
        state_file = (resolved_work_dir / state_file).resolve()

    project_id = raw.get("project_id") or os.environ.get("ANTIGRAVITY_PROJECT_ID") or None
    return PlanSpec(
        project_id=str(project_id) if project_id else None,
        state_file=state_file,
        max_state_bytes=max(256, int(raw.get("max_state_bytes") or DEFAULT_MAX_STATE_BYTES)),
        poll_interval_sec=max(0.2, float(raw.get("poll_interval_sec") or DEFAULT_POLL_INTERVAL_SEC)),
        phases=phases,
        work_dir=resolved_work_dir,
    )


def _utf8_safe_prefix(data: bytes, max_bytes: int) -> str:
    return data[:max(0, max_bytes)].decode("utf-8", errors="ignore")


def _utf8_safe_suffix(data: bytes, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    start = max(0, len(data) - max_bytes)
    while start < len(data) and (data[start] & 0xC0) == 0x80:
        start += 1
    return data[start:].decode("utf-8", errors="ignore")


def read_bounded_state(state_file: Path, max_bytes: int) -> str:
    """Read state.md up to max_bytes, preserving head (Goal) and tail (Next Step) UTF-8 safely."""
    if not state_file.is_file():
        return ""
    data = state_file.read_bytes()
    full_text = data.decode("utf-8", errors="replace").strip()
    if not full_text:
        return ""
    full_bytes = full_text.encode("utf-8")
    if len(full_bytes) <= max_bytes:
        return full_text

    marker = f"\n\n[...truncated middle of state.md to fit {max_bytes}B...]\n\n"
    marker_bytes = marker.encode("utf-8")
    if max_bytes <= len(marker_bytes) + 32:
        return _utf8_safe_prefix(full_bytes, max_bytes).strip()

    budget = max_bytes - len(marker_bytes)
    head_budget = max(16, int(budget * 0.30))
    tail_budget = max(16, budget - head_budget)

    head_raw = _utf8_safe_prefix(full_bytes, head_budget)
    nl_head = head_raw.rfind("\n")
    if nl_head >= len(head_raw) // 2:
        head_raw = head_raw[:nl_head]
    head_text = head_raw.rstrip()

    tail_raw = _utf8_safe_suffix(full_bytes, tail_budget)
    nl_tail = tail_raw.find("\n")
    if 0 <= nl_tail <= len(tail_raw) // 2:
        tail_raw = tail_raw[nl_tail + 1 :]
    tail_text = tail_raw.lstrip()

    combined = f"{head_text}{marker}{tail_text}".strip()
    while len(combined.encode("utf-8")) > max_bytes and len(tail_text) > 16:
        tail_bytes = tail_text.encode("utf-8")
        excess = len(combined.encode("utf-8")) - max_bytes
        tail_text = _utf8_safe_suffix(tail_bytes, max(0, len(tail_bytes) - excess)).lstrip()
        combined = f"{head_text}{marker}{tail_text}".strip()
    return combined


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

    def mark_timed_out(self, conversation_id: str, tags: list[str] | None = None) -> bool:
        """Best-effort annotation marking a timed-out conversation while preserving existing tags."""
        existing_tags: list[str] = []
        try:
            conv = self.call("GetConversation", {"conversationId": conversation_id})
            ann = conv.get("annotations") or {}
            meta = conv.get("metadata") or {}
            raw_tags = ann.get("tags") or meta.get("tags") or []
            if isinstance(raw_tags, list):
                existing_tags = [str(t) for t in raw_tags if t]
        except RuntimeError:
            pass

        merged_tags = list(dict.fromkeys([*existing_tags, *(tags or []), "timed-out"]))
        try:
            self.call(
                "UpdateConversation",
                {
                    "conversationId": conversation_id,
                    "annotations": {"tags": merged_tags},
                },
            )
            return True
        except RuntimeError:
            return False


def wait_for_idle(
    client: ConversationClient,
    conversation_id: str,
    timeout_sec: float,
    poll_interval_sec: float,
) -> str:
    """Poll GetConversation until RUN_STATE_IDLE or abort on cancelling/timeout."""
    now = time.monotonic()
    deadline = now + timeout_sec
    startup_grace_deadline = now + min(timeout_sec, poll_interval_sec * 3.0)
    seen_running = False
    while True:
        run_state = client.get_run_state(conversation_id)
        now = time.monotonic()
        if run_state == "RUN_STATE_RUNNING":
            seen_running = True
        elif run_state == "RUN_STATE_IDLE":
            if seen_running or now >= startup_grace_deadline or now >= deadline:
                return run_state
            time.sleep(min(poll_interval_sec, max(0.0, deadline - now)))
            continue
        elif run_state == "RUN_STATE_CANCELLING":
            raise RuntimeError(f"Conversation {conversation_id} was cancelled ({run_state})")
        if now >= deadline:
            raise TimeoutError(
                f"Conversation {conversation_id} timed out after {timeout_sec}s (state={run_state})"
            )
        time.sleep(min(poll_interval_sec, max(0.0, deadline - now)))


def _decode_stream(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _kill_win32_process_tree(root_pid: int) -> None:
    """Terminate root_pid and all descendant processes via Win32 Toolhelp32 snapshot."""
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_TERMINATE = 0x0001
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return

    children_map: dict[int, list[int]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                children_map.setdefault(entry.th32ParentProcessID, []).append(
                    entry.th32ProcessID
                )
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)

    order: list[int] = []
    queue = [root_pid]
    seen: set[int] = set()
    while queue:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        order.append(pid)
        queue.extend(children_map.get(pid, []))

    for pid in reversed(order):
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if handle:
            try:
                kernel32.TerminateProcess(handle, 124)
            finally:
                kernel32.CloseHandle(handle)


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        try:
            _kill_win32_process_tree(proc.pid)
        except OSError:
            pass
    else:
        try:
            import signal

            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, AttributeError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def run_verify(
    verify_cmd: str,
    cwd: Path,
    timeout_sec: float = DEFAULT_VERIFY_TIMEOUT_SEC,
    verify_shell: str | None = None,
) -> tuple[int, str]:
    """Run local deterministic verification command without consuming LLM tokens."""
    shell_mode = (
        verify_shell.strip().lower()
        if isinstance(verify_shell, str) and verify_shell.strip()
        else None
    )
    if shell_mode not in (None, *VALID_VERIFY_SHELLS):
        raise ValueError(f"Invalid verify_shell: {verify_shell!r}")

    if shell_mode in (None, "default"):
        cmd: str | list[str] = verify_cmd
        use_shell = True
    elif shell_mode == "powershell":
        exe = "powershell" if os.name == "nt" else "pwsh"
        cmd = [exe, "-NoProfile", "-Command", verify_cmd]
        use_shell = False
    elif shell_mode == "cmd":
        cmd = ["cmd", "/c", verify_cmd]
        use_shell = False
    else:
        cmd = ["sh", "-c", verify_cmd]
        use_shell = False

    popen_kwargs: dict[str, Any] = {
        "shell": use_shell,
        "cwd": str(cwd),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    else:
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(proc)
        try:
            rem_out, rem_err = proc.communicate(timeout=2)
        except (OSError, subprocess.SubprocessError):
            rem_out, rem_err = "", ""
        out = _decode_stream(exc.stdout) + _decode_stream(rem_out)
        err = _decode_stream(exc.stderr) + _decode_stream(rem_err)
        proc_output = "\n".join(part for part in (out, err) if part).strip()
        tail = _tail_lines(proc_output)
        header = f"verify_cmd timed out after {timeout_sec}s"
        return 124, f"{header}\n{tail}".strip() if tail else header

    combined = "\n".join(part for part in (stdout, stderr) if part).strip()
    return proc.returncode, _tail_lines(combined)


def _state_fingerprint(state_file: Path) -> tuple[bool, int, str]:
    if not state_file.is_file():
        return False, 0, ""
    data = state_file.read_bytes()
    return True, len(data), hashlib.sha256(data).hexdigest()


def execute_plan(
    plan: PlanSpec,
    client: ConversationClient | None,
    dry_run: bool = False,
    work_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Execute all phases sequentially with fresh sessions and bounded state handoffs."""
    plan.state_file.parent.mkdir(parents=True, exist_ok=True)
    cwd = work_dir.resolve() if work_dir is not None else plan.work_dir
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
            before_fp = _state_fingerprint(plan.state_file)
            prompt = build_phase_prompt(phase, plan.state_file, prior_state, failure_tail)
            title = f"[harness:{phase.name}] attempt {attempt}"
            phase_tags = ["agy-harness", phase.name]
            conv_id = client.create_conversation(
                title=title,
                model=phase.model,
                tags=phase_tags,
                prompt_text=prompt,
                project_id=plan.project_id,
            )
            conv_ids.append(conv_id)
            try:
                wait_for_idle(client, conv_id, phase.timeout_sec, plan.poll_interval_sec)
            except TimeoutError as exc:
                tagged = client.mark_timed_out(conv_id, phase_tags)
                tag_status = (
                    "was tagged 'timed-out'"
                    if tagged
                    else "could not be tagged 'timed-out' (UpdateConversation failed)"
                )
                raise TimeoutError(
                    f"{exc}. Antigravity ConversationService has no cancel RPC; "
                    f"conversation '{conv_id}' {tag_status} and may still be running in the background."
                ) from exc

            if phase.needs_state_update:
                after_fp = _state_fingerprint(plan.state_file)
                state_updated = after_fp[0] and after_fp[1] > 0 and after_fp[2] != before_fp[2]
                if not state_updated and not phase.verify_cmd:
                    failure_tail = (
                        f"Phase ended in RUN_STATE_IDLE without updating {plan.state_file}; "
                        "complete the phase work and write handoff state."
                    )
                    continue
            else:
                state_updated = True

            if not phase.verify_cmd:
                passed = True
                break

            rc, tail = run_verify(
                phase.verify_cmd,
                cwd,
                timeout_sec=phase.verify_timeout_sec,
                verify_shell=phase.verify_shell,
            )
            if rc == 0 and state_updated:
                passed = True
                break
            parts: list[str] = []
            if rc != 0:
                parts.append(f"exit_code={rc}\n{tail}".strip())
            if not state_updated:
                parts.append(
                    f"verify_cmd succeeded but {plan.state_file} was not updated (require_state_update=true)."
                )
            failure_tail = "\n".join(parts).strip()

        if not passed:
            raise RuntimeError(
                f"Phase '{phase.name}' failed after {attempts} attempt(s): {failure_tail}"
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
    parser.add_argument("--work-dir", default=None, help="Project working directory (defaults to CWD)")
    parser.add_argument("--dry-run", action="store_true", help="Validate plan and preview prompts")
    parser.add_argument("--ls-address", default=None, help="Override ANTIGRAVITY_LS_ADDRESS")
    parser.add_argument("--csrf-token", default=None, help="Override ANTIGRAVITY_CSRF_TOKEN")
    args = parser.parse_args(argv)

    work_dir = Path(args.work_dir) if args.work_dir else None
    plan = load_plan(args.plan, work_dir=work_dir)
    if args.dry_run:
        results = execute_plan(plan, client=None, dry_run=True, work_dir=work_dir)
        print(json.dumps({"dry_run": True, "state_file": str(plan.state_file), "work_dir": str(plan.work_dir), "phases": results}, ensure_ascii=False, indent=2))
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
    results = execute_plan(plan, client=client, dry_run=False, work_dir=work_dir)
    print(json.dumps({"dry_run": False, "phases": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
