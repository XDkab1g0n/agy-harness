"""Integration tests for runner/phase_runner.py using a local mock ConversationService."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

RUNNER_DIR = Path(__file__).resolve().parents[1] / "runner"
sys.path.insert(0, str(RUNNER_DIR))

from phase_runner import (  # noqa: E402
    ConversationClient,
    execute_plan,
    load_plan,
    read_bounded_state,
)


class _MockServerState:
    def __init__(
        self,
        *,
        on_get_idle=None,
        always_running: bool = False,
        existing_tags: list[str] | None = None,
        state_sequences: dict[str, list[str]] | None = None,
    ) -> None:
        self.created: list[dict] = []
        self.updated: list[dict] = []
        self.poll_counts: dict[str, int] = {}
        self.on_get_idle = on_get_idle
        self.always_running = always_running
        self.existing_tags = list(existing_tags or [])
        self.state_sequences = state_sequences or {}


def _make_handler(state: _MockServerState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path.endswith("/CreateConversation"):
                cid = f"mock-conv-{len(state.created) + 1}"
                state.created.append({"id": cid, "payload": body})
                state.poll_counts[cid] = 0
                resp = {"conversation": {"id": cid}}
            elif self.path.endswith("/GetConversation"):
                cid = body["conversationId"]
                state.poll_counts[cid] += 1
                idx = state.poll_counts[cid] - 1
                if cid in state.state_sequences:
                    seq = state.state_sequences[cid]
                    run_state = seq[min(idx, len(seq) - 1)]
                elif state.always_running or state.poll_counts[cid] == 1:
                    run_state = "RUN_STATE_RUNNING"
                else:
                    run_state = "RUN_STATE_IDLE"
                if run_state == "RUN_STATE_IDLE" and state.on_get_idle is not None:
                    state.on_get_idle(cid)
                resp = {
                    "conversation": {"id": cid},
                    "annotations": {"tags": state.existing_tags},
                    "state": {"runState": run_state},
                }
            elif self.path.endswith("/UpdateConversation"):
                state.updated.append(body)
                resp = {"conversation": {"id": body.get("conversationId", "")}}
            else:
                self.send_response(404)
                self.end_headers()
                return

            encoded = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    return Handler


class TestPhaseRunner(unittest.TestCase):
    def test_dry_run_builds_prompts_with_bounded_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_file = tmp_path / ".harness" / "state.md"
            state_file.parent.mkdir(parents=True)
            state_file.write_text("prior finding: module A is clean", encoding="utf-8")
            plan_file = tmp_path / "plan.json"
            plan_file.write_text(
                json.dumps(
                    {
                        "state_file": str(state_file),
                        "phases": [
                            {"name": "p1", "model": "flash", "prompt": "Do step 1"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            plan = load_plan(plan_file)
            out = execute_plan(plan, client=None, dry_run=True)
            self.assertEqual(len(out), 1)
            self.assertIn("prior finding: module A is clean", out[0]["prompt_preview"])

    def test_multi_phase_execution_with_verify_retry_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_file = tmp_path / ".harness" / "state.md"
            state_file.parent.mkdir(parents=True)
            state_file.write_text("phase-0 handoff", encoding="utf-8")

            def _write_explore_handoff(cid: str) -> None:
                if cid == "mock-conv-1":
                    state_file.write_text("explore phase completed", encoding="utf-8")

            server_state = _MockServerState(on_get_idle=_write_explore_handoff)
            server = HTTPServer(("127.0.0.1", 0), _make_handler(server_state))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            try:
                marker = tmp_path / "verify_ok.flag"
                # First verify call fails and prints 50 lines; creates flag so retry passes.
                verify_script = tmp_path / "verify.py"
                verify_script.write_text(
                    "\n".join(
                        [
                            "from pathlib import Path",
                            "import sys",
                            f"flag = Path(r'{marker}')",
                            "if not flag.exists():",
                            "    for i in range(50):",
                            "        print(f'noise line {i}')",
                            "    print('ROOT_CAUSE_FAIL_TAIL')",
                            "    flag.write_text('ok')",
                            "    sys.exit(1)",
                            "print('ALL_GOOD')",
                        ]
                    ),
                    encoding="utf-8",
                )

                plan_file = tmp_path / "plan.json"
                plan_file.write_text(
                    json.dumps(
                        {
                            "project_id": "proj-1",
                            "state_file": str(state_file),
                            "poll_interval_sec": 0.2,
                            "phases": [
                                {"name": "explore", "model": "flash", "prompt": "Explore repo"},
                                {
                                    "name": "verify",
                                    "model": "pro",
                                    "prompt": "Fix and verify",
                                    "verify_cmd": f'"{sys.executable}" "{verify_script}"',
                                    "max_retries": 1,
                                },
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                plan = load_plan(plan_file, work_dir=tmp_path)
                client = ConversationClient(f"127.0.0.1:{port}", "csrf-test")
                summary = execute_plan(plan, client=client, dry_run=False, work_dir=tmp_path)

                self.assertEqual(len(summary), 2)
                self.assertEqual(summary[0]["conversations"], ["mock-conv-1"])
                self.assertEqual(summary[1]["conversations"], ["mock-conv-2", "mock-conv-3"])
                # Retry prompt includes bounded tail from verify failure, not noise line 0.
                retry_prompt = server_state.created[2]["payload"]["prompt"][0]["text"]
                self.assertIn("ROOT_CAUSE_FAIL_TAIL", retry_prompt)
                self.assertNotIn("noise line 0\n", retry_prompt)
            finally:
                server.shutdown()
                server.server_close()

    def test_relative_state_file_resolves_against_work_dir_not_harness_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plan_file = tmp_path / ".harness" / "plan.json"
            plan_file.parent.mkdir(parents=True)
            plan_file.write_text(
                json.dumps(
                    {
                        "state_file": ".harness/state.md",
                        "phases": [
                            {
                                "name": "verify-cwd",
                                "model": "flash",
                                "prompt": "Check cwd",
                                "verify_cmd": f'"{sys.executable}" -c "import pathlib; assert pathlib.Path(\'root_marker.txt\').exists()"',
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (tmp_path / "root_marker.txt").write_text("ok", encoding="utf-8")

            plan = load_plan(plan_file, work_dir=tmp_path)
            self.assertEqual(plan.state_file, (tmp_path / ".harness" / "state.md").resolve())
            self.assertEqual(plan.work_dir, tmp_path.resolve())

            server_state = _MockServerState()
            server = HTTPServer(("127.0.0.1", 0), _make_handler(server_state))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = ConversationClient(f"127.0.0.1:{port}", "csrf-test")
                summary = execute_plan(plan, client=client, dry_run=False)
                self.assertEqual(summary[0]["status"], "passed")
            finally:
                server.shutdown()
                server.server_close()

    def test_idle_without_state_update_retries_and_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_file = tmp_path / ".harness" / "state.md"
            state_file.parent.mkdir(parents=True)
            state_file.write_text("initial state", encoding="utf-8")
            plan_file = tmp_path / "plan.json"
            plan_file.write_text(
                json.dumps(
                    {
                        "state_file": ".harness/state.md",
                        "poll_interval_sec": 0.2,
                        "phases": [
                            {"name": "explore", "model": "flash", "prompt": "Write findings", "max_retries": 1}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            plan = load_plan(plan_file, work_dir=tmp_path)

            server_state = _MockServerState()
            server = HTTPServer(("127.0.0.1", 0), _make_handler(server_state))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = ConversationClient(f"127.0.0.1:{port}", "csrf-test")
                with self.assertRaises(RuntimeError) as ctx:
                    execute_plan(plan, client=client, dry_run=False)
                self.assertIn("without updating", str(ctx.exception))
                self.assertEqual(len(server_state.created), 2)
            finally:
                server.shutdown()
                server.server_close()

    def test_verify_cmd_timeout_returns_124_and_triggers_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plan_file = tmp_path / "plan.json"
            plan_file.write_text(
                json.dumps(
                    {
                        "state_file": ".harness/state.md",
                        "poll_interval_sec": 0.2,
                        "phases": [
                            {
                                "name": "slow-verify",
                                "model": "flash",
                                "prompt": "Run test",
                                "verify_cmd": f'"{sys.executable}" -c "import time; time.sleep(5)"',
                                "verify_timeout_sec": 1.0,
                                "max_retries": 1,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            plan = load_plan(plan_file, work_dir=tmp_path)

            server_state = _MockServerState()
            server = HTTPServer(("127.0.0.1", 0), _make_handler(server_state))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # Script prints 50 lines then sleeps 10s; process-tree kill should abort in ~1s/attempt.
                verify_cmd = (
                    f'"{sys.executable}" -c "import time; '
                    '[print(f\'out-{i}\', flush=True) for i in range(50)]; time.sleep(10)"'
                )
                plan_file.write_text(
                    json.dumps(
                        {
                            "state_file": ".harness/state.md",
                            "poll_interval_sec": 0.2,
                            "phases": [
                                {
                                    "name": "slow-verify",
                                    "model": "flash",
                                    "prompt": "Run test",
                                    "verify_cmd": verify_cmd,
                                    "verify_timeout_sec": 1.0,
                                    "max_retries": 1,
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                plan = load_plan(plan_file, work_dir=tmp_path)
                client = ConversationClient(f"127.0.0.1:{port}", "csrf-test")
                t0 = time.monotonic()
                with self.assertRaises(RuntimeError) as ctx:
                    execute_plan(plan, client=client, dry_run=False)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 8.0)
                self.assertIn("exit_code=124", str(ctx.exception))
                self.assertIn("timed out after 1.0s", str(ctx.exception))
                self.assertEqual(len(server_state.created), 2)
            finally:
                server.shutdown()
                server.server_close()

    def test_phase_timeout_marks_conversation_timed_out_and_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plan_file = tmp_path / "plan.json"
            plan_file.write_text(
                json.dumps(
                    {
                        "state_file": ".harness/state.md",
                        "poll_interval_sec": 0.2,
                        "phases": [
                            {
                                "name": "stuck-phase",
                                "model": "flash",
                                "prompt": "Run forever",
                                "timeout_sec": 0.3,
                                "max_retries": 0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            plan = load_plan(plan_file, work_dir=tmp_path)

            server_state = _MockServerState(
                always_running=True,
                existing_tags=["user-label"],
            )
            server = HTTPServer(("127.0.0.1", 0), _make_handler(server_state))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = ConversationClient(f"127.0.0.1:{port}", "csrf-test")
                with self.assertRaises(TimeoutError) as ctx:
                    execute_plan(plan, client=client, dry_run=False)
                self.assertIn("may still be running in the background", str(ctx.exception))
                self.assertIn("was tagged 'timed-out'", str(ctx.exception))
                self.assertEqual(len(server_state.updated), 1)
                tags = server_state.updated[0]["annotations"]["tags"]
                self.assertIn("user-label", tags)
                self.assertIn("timed-out", tags)
            finally:
                server.shutdown()
                server.server_close()

    def test_wait_for_idle_survives_initial_idle_polls_before_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_file = tmp_path / ".harness" / "state.md"
            state_file.parent.mkdir(parents=True)
            state_file.write_text("before", encoding="utf-8")

            def _on_idle(cid: str) -> None:
                if server_state.poll_counts[cid] >= 4:
                    state_file.write_text("after running", encoding="utf-8")

            server_state = _MockServerState(
                on_get_idle=_on_idle,
                state_sequences={
                    "mock-conv-1": [
                        "RUN_STATE_IDLE",
                        "RUN_STATE_IDLE",
                        "RUN_STATE_RUNNING",
                        "RUN_STATE_IDLE",
                    ]
                },
            )
            server = HTTPServer(("127.0.0.1", 0), _make_handler(server_state))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                plan_file = tmp_path / "plan.json"
                plan_file.write_text(
                    json.dumps(
                        {
                            "state_file": ".harness/state.md",
                            "poll_interval_sec": 0.2,
                            "phases": [
                                {"name": "explore", "model": "flash", "prompt": "Explore", "max_retries": 0}
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                plan = load_plan(plan_file, work_dir=tmp_path)
                client = ConversationClient(f"127.0.0.1:{port}", "csrf-test")
                summary = execute_plan(plan, client=client, dry_run=False)
                self.assertEqual(summary[0]["status"], "passed")
                self.assertEqual(server_state.poll_counts["mock-conv-1"], 4)
            finally:
                server.shutdown()
                server.server_close()

    def test_verify_cmd_respects_explicit_require_state_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_file = tmp_path / ".harness" / "state.md"
            state_file.parent.mkdir(parents=True)
            state_file.write_text("unchanged", encoding="utf-8")
            plan_file = tmp_path / "plan.json"
            plan_file.write_text(
                json.dumps(
                    {
                        "state_file": ".harness/state.md",
                        "poll_interval_sec": 0.2,
                        "phases": [
                            {
                                "name": "build-and-handoff",
                                "model": "pro",
                                "prompt": "Build and update state",
                                "verify_cmd": f'"{sys.executable}" -c "print(\'ok\')"',
                                "require_state_update": True,
                                "max_retries": 0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            plan = load_plan(plan_file, work_dir=tmp_path)
            server_state = _MockServerState()
            server = HTTPServer(("127.0.0.1", 0), _make_handler(server_state))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = ConversationClient(f"127.0.0.1:{port}", "csrf-test")
                with self.assertRaises(RuntimeError) as ctx:
                    execute_plan(plan, client=client, dry_run=False)
                self.assertIn("require_state_update=true", str(ctx.exception))
            finally:
                server.shutdown()
                server.server_close()

    def test_read_bounded_state_preserves_goal_and_tail_utf8_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.md"
            middle_lines = "\n".join(f"- 中文紀錄第 {i} 行：測試多位元組截斷安全" for i in range(60))
            content = (
                "## Goal\nPreserve critical Goal section at top.\n\n"
                f"## Verified Facts\n{middle_lines}\n\n"
                "## Next Step\nFINAL_NEXT_STEP_MARKER\n"
            )
            state_file.write_text(content, encoding="utf-8")

            bounded = read_bounded_state(state_file, max_bytes=600)
            self.assertLessEqual(len(bounded.encode("utf-8")), 600)
            self.assertIn("Preserve critical Goal section at top.", bounded)
            self.assertIn("FINAL_NEXT_STEP_MARKER", bounded)
            self.assertIn("truncated middle", bounded)
            self.assertNotIn("\ufffd", bounded)

    def test_verify_shell_powershell_and_validation(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bad_plan = tmp_path / "bad_plan.json"
            bad_plan.write_text(
                json.dumps(
                    {
                        "phases": [
                            {
                                "name": "bad",
                                "prompt": "p",
                                "verify_cmd": "echo ok",
                                "verify_shell": "zsh",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_plan(bad_plan, work_dir=tmp_path)

            if os.name == "nt":
                plan_file = tmp_path / "ps_plan.json"
                plan_file.write_text(
                    json.dumps(
                        {
                            "state_file": ".harness/state.md",
                            "poll_interval_sec": 0.2,
                            "phases": [
                                {
                                    "name": "ps-verify",
                                    "model": "flash",
                                    "prompt": "Check PS",
                                    "verify_cmd": "Write-Output 'ps_ok'; exit 0",
                                    "verify_shell": "powershell",
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                plan = load_plan(plan_file, work_dir=tmp_path)
                self.assertEqual(plan.phases[0].verify_shell, "powershell")
                server_state = _MockServerState()
                server = HTTPServer(("127.0.0.1", 0), _make_handler(server_state))
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    client = ConversationClient(f"127.0.0.1:{port}", "csrf-test")
                    summary = execute_plan(plan, client=client, dry_run=False)
                    self.assertEqual(summary[0]["status"], "passed")
                finally:
                    server.shutdown()
                    server.server_close()


if __name__ == "__main__":
    unittest.main()
