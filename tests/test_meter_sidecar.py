"""Unit and HTTP integration tests for the AGY Meter sidecar server."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SIDECAR_DIR = Path(__file__).resolve().parents[1] / "plugins" / "agy-harness" / "sidecars" / "meter"
sys.path.insert(0, str(SIDECAR_DIR))

from server import create_server  # noqa: E402


class TestMeterSidecar(unittest.TestCase):
    def _write_sample_conversation(
        self,
        app_dir: Path,
        plugin_data_dir: Path,
        conv_id: str,
        *,
        input_tokens: int,
        cache_read_tokens: int,
        alert_code: str | None = None,
    ) -> None:
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        transcript = logs_dir / "transcript_full.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "step_index": 0,
                            "type": "USER_INPUT",
                            "status": "DONE",
                            "created_at": "2026-12-06T10:00:00Z",
                        }
                    ),
                    json.dumps(
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-12-06T10:00:25Z",
                            "model": "gemini-4-neon-high",
                            "input_tokens": input_tokens,
                            "cache_read_tokens": cache_read_tokens,
                            "output_tokens": 250,
                            "tool_calls": [{"name": "read_file"}, {"name": "run_command"}],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        state_dir = plugin_data_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        state: dict = {
            "transcript_cursor": {
                "version": 1,
                "path": str(transcript.resolve()),
                "offset": 0,
                "acc": {},
            }
        }
        if alert_code:
            state["last_alert_code"] = alert_code
            state["last_alert_severity"] = "WARN"
            state["last_alert_step"] = 1
        (state_dir / f"{conv_id}.json").write_text(json.dumps(state), encoding="utf-8")

    def test_sidecar_routes_and_telemetry_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app_dir = tmp_path / "antigravity"
            plugin_data = tmp_path / "plugin_data"
            conv_id = "conv-sidecar-001"
            self._write_sample_conversation(
                app_dir,
                plugin_data,
                conv_id,
                input_tokens=10000,
                cache_read_tokens=115000,
                alert_code="WARN_CTX",
            )

            server = create_server(
                host="127.0.0.1",
                port=0,
                app_data_dir=app_dir,
                plugin_data_dir=plugin_data,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                with urlopen(f"{base}/health", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(health["ok"])

                with urlopen(f"{base}/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("AGY Meter", html)
                    self.assertIn("/api/meter", html)

                with urlopen(f"{base}/preload.js", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("sidecar", resp.read().decode("utf-8").lower())

                with urlopen(f"{base}/api/meter?conversationId={conv_id}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    snap = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(snap["ok"])
                    self.assertEqual(snap["conversationId"], conv_id)
                    self.assertEqual(snap["status"], "WARN")
                    self.assertEqual(snap["metrics"]["context_tokens"], 125000)
                    self.assertEqual(snap["metrics"]["latest_cache_hit_pct"], 92.0)
                    self.assertEqual(snap["metrics"]["invocations"], 1)
                    self.assertEqual(snap["metrics"]["tool_calls"], 2)
                    self.assertEqual(snap["thresholds"]["warn_context_tokens"], 120000)
                    self.assertEqual(snap["alert"]["code"], "WARN_CTX")

                # Omitting conversationId falls back to newest conversation state file
                # when ANTIGRAVITY_CONVERSATION_ID is not set in the environment
                with mock.patch.dict("os.environ", {"ANTIGRAVITY_CONVERSATION_ID": ""}):
                    with urlopen(f"{base}/api/meter", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        auto_snap = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(auto_snap["conversationId"], conv_id)

                # Traversal / invalid conversationId returns HTTP 400
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"{base}/api/meter?conversationId=../escape", timeout=5)
                self.assertEqual(ctx.exception.code, 400)
                err_body = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertFalse(err_body["ok"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_sidecar_clears_recovered_alert_sorts_by_transcript_mtime_and_restricts_cors(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app_dir = tmp_path / "antigravity"
            plugin_data = tmp_path / "plugin_data"

            older_conv = "conv-older"
            newer_conv = "conv-newer"
            self._write_sample_conversation(
                app_dir,
                plugin_data,
                older_conv,
                input_tokens=5000,
                cache_read_tokens=20000,
                alert_code="TURN_SPIN",
            )
            self._write_sample_conversation(
                app_dir,
                plugin_data,
                newer_conv,
                input_tokens=5000,
                cache_read_tokens=20000,
            )

            older_transcript = app_dir / "brain" / older_conv / ".system_generated" / "logs" / "transcript_full.jsonl"
            newer_transcript = app_dir / "brain" / newer_conv / ".system_generated" / "logs" / "transcript_full.jsonl"
            older_state = plugin_data / "state" / f"{older_conv}.json"
            newer_state = plugin_data / "state" / f"{newer_conv}.json"
            os.utime(older_transcript, (1000, 1000))
            os.utime(older_state, (1000, 1000))
            os.utime(newer_state, (1500, 1500))
            os.utime(newer_transcript, (2000, 2000))
            # Make older brain dir newer than newer brain dir to prove sorting uses transcript mtime
            os.utime(app_dir / "brain" / older_conv, (3000, 3000))
            os.utime(app_dir / "brain" / newer_conv, (500, 500))

            server = create_server(
                host="127.0.0.1",
                port=0,
                app_data_dir=app_dir,
                plugin_data_dir=plugin_data,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                # Recovered conversation with stale last_alert_code reports no active alert
                with urlopen(f"{base}/api/meter?conversationId={older_conv}", timeout=5) as resp:
                    snap = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(snap["status"], "OK")
                    self.assertIsNone(snap["alert"]["code"])
                    self.assertEqual(snap["alert"]["severity"], "NONE")
                    self.assertEqual(snap["alert"]["lastCode"], "TURN_SPIN")
                    self.assertEqual(snap["recentConversations"][0]["id"], newer_conv)

                # External / spoofed origins receive no Access-Control-Allow-Origin
                for bad_origin in ("https://evil.example", "http://localhost.evil.com"):
                    req = Request(f"{base}/health", headers={"Origin": bad_origin})
                    with urlopen(req, timeout=5) as resp:
                        self.assertIsNone(resp.headers.get("Access-Control-Allow-Origin"))

                # Allowed local origins receive reflected Access-Control-Allow-Origin
                for good_origin in ("sidecar://agy-harness", "http://127.0.0.1:8000"):
                    req = Request(f"{base}/health", headers={"Origin": good_origin})
                    with urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), good_origin)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
