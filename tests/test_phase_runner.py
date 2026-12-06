"""Integration tests for runner/phase_runner.py using a local mock ConversationService."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

RUNNER_DIR = Path(__file__).resolve().parents[1] / "runner"
sys.path.insert(0, str(RUNNER_DIR))

from phase_runner import ConversationClient, execute_plan, load_plan  # noqa: E402


class _MockServerState:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.poll_counts: dict[str, int] = {}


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
                run_state = "RUN_STATE_RUNNING" if state.poll_counts[cid] == 1 else "RUN_STATE_IDLE"
                resp = {"conversation": {"id": cid}, "state": {"runState": run_state}}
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
        server_state = _MockServerState()
        server = HTTPServer(("127.0.0.1", 0), _make_handler(server_state))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state_file = tmp_path / ".harness" / "state.md"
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
                state_file.parent.mkdir(parents=True)
                state_file.write_text("phase-0 handoff", encoding="utf-8")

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
                plan = load_plan(plan_file)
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


if __name__ == "__main__":
    unittest.main()
