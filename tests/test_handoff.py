"""Tests for runner/handoff.py fresh-session handoff helper."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

RUNNER_DIR = Path(__file__).resolve().parents[1] / "runner"
sys.path.insert(0, str(RUNNER_DIR))

from handoff import run_handoff  # noqa: E402
from phase_runner import ConversationClient  # noqa: E402


class TestHandoff(unittest.TestCase):
    def test_dry_run_cli_with_state_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.md"
            state_file.write_text("Goal: fix auth\nNext Step: run pytest", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(RUNNER_DIR / "handoff.py"), "--state", str(state_file), "--dry-run"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["dry_run"])
            self.assertIn("Goal: fix auth", out["prompt_preview"])

    def test_live_handoff_creates_conversation_with_tags(self) -> None:
        captured: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                captured.append(body)
                resp = json.dumps({"conversation": {"id": "handoff-conv-1"}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                state_file = Path(tmp) / "state.md"
                state_file.write_text("Verified: module B ok\nNext Step: patch C", encoding="utf-8")
                client = ConversationClient(f"127.0.0.1:{port}", "csrf-test")
                res = run_handoff(
                    state_file=state_file,
                    project_id="proj-x",
                    client=client,
                    dry_run=False,
                )
                self.assertEqual(res["conversation_id"], "handoff-conv-1")
                self.assertEqual(captured[0]["tags"], ["agy-harness", "handoff"])
                self.assertEqual(captured[0]["projectId"], "proj-x")
                self.assertIn("Verified: module B ok", captured[0]["prompt"][0]["text"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
