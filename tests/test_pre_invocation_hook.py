"""Subprocess integration tests for pre_invocation.py hook contract."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins" / "agy-harness"


class TestPreInvocationHook(unittest.TestCase):
    def _run_hook(self, stdin_text: str, env_extra: dict[str, str] | None = None) -> dict:
        env = dict(os.environ)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            'cmd /c "python hooks/pre_invocation.py"',
            cwd=str(PLUGIN_ROOT),
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            shell=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        return json.loads(proc.stdout)

    def test_hook_silent_on_normal_invocation_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transcript = tmp_path / "transcript.jsonl"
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
                                "input_tokens": 3000,
                                "cache_read_tokens": 27000,
                                "output_tokens": 150,
                                "tool_calls": [{"name": "read_file"}],
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            payload = {
                "conversationId": "conv-test-01",
                "transcriptPath": str(transcript),
                "invocationNum": 1,
                "hookEventName": "PreInvocation",
            }
            resp = self._run_hook(
                json.dumps(payload),
                env_extra={"PLUGIN_DATA": str(tmp_path / "plugin_data")},
            )
            self.assertEqual(resp, {})

    def test_hook_emits_plain_alert_without_metadata_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            transcript = tmp_path / "transcript.jsonl"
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
                                "input_tokens": 10000,
                                "cache_read_tokens": 80000,
                                "output_tokens": 150,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            payload = {
                "conversationId": "conv-alert-01",
                "transcriptPath": str(transcript),
                "invocationNum": 1,
                "hookEventName": "PreInvocation",
            }
            resp = self._run_hook(
                json.dumps(payload),
                env_extra={"PLUGIN_DATA": str(tmp_path / "plugin_data")},
            )
            step = resp["injectSteps"][0]["systemMessage"]
            self.assertTrue(step["systemMessage"].startswith("[harness] ctx=90.0k"))
            self.assertNotIn("metadata", step)

    def test_hook_emits_ui_meter_when_emit_user_markdown_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plugin_data = tmp_path / "plugin_data"
            plugin_data.mkdir(parents=True, exist_ok=True)
            (plugin_data / "config.json").write_text(
                json.dumps({"emit_user_markdown": True}),
                encoding="utf-8",
            )
            transcript = tmp_path / "transcript.jsonl"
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
                                "input_tokens": 3000,
                                "cache_read_tokens": 27000,
                                "output_tokens": 150,
                                "tool_calls": [{"name": "read_file"}],
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            payload = {
                "conversationId": "conv-test-ui-01",
                "transcriptPath": str(transcript),
                "invocationNum": 1,
                "hookEventName": "PreInvocation",
            }
            resp = self._run_hook(
                json.dumps(payload),
                env_extra={"PLUGIN_DATA": str(plugin_data)},
            )
            step = resp["injectSteps"][0]["systemMessage"]
            self.assertEqual(step["systemMessage"], "")
            self.assertIn("30.0k", step["metadata"]["user_markdown"])
            self.assertIn("90.0%", step["metadata"]["user_markdown"])

    def test_hook_fails_open_on_malformed_stdin(self) -> None:
        resp = self._run_hook("<<<NOT_JSON>>>")
        self.assertEqual(resp, {})

    def test_hook_outputs_valid_utf8_json_without_pythonutf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plugin_data = tmp_path / "plugin_data"
            plugin_data.mkdir(parents=True, exist_ok=True)
            (plugin_data / "config.json").write_text(
                json.dumps({"emit_user_markdown": True}),
                encoding="utf-8",
            )
            transcript = tmp_path / "transcript.jsonl"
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
                                "created_at": "2026-12-06T10:00:10Z",
                                "input_tokens": 5000,
                                "cache_read_tokens": 20000,
                                "output_tokens": 100,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            env = {
                k: v
                for k, v in os.environ.items()
                if k.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING")
            }
            env["PLUGIN_DATA"] = str(plugin_data)
            payload = json.dumps(
                {
                    "conversationId": "conv-cp950-test",
                    "transcriptPath": str(transcript),
                    "invocationNum": 1,
                    "hookEventName": "PreInvocation",
                }
            ).encode("utf-8")
            proc = subprocess.run(
                'cmd /c "python hooks/pre_invocation.py"',
                cwd=str(PLUGIN_ROOT),
                input=payload,
                capture_output=True,
                env=env,
                shell=True,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            decoded = proc.stdout.decode("utf-8")
            resp = json.loads(decoded)
            md = resp["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("25.0k", md)

    def test_hook_persists_incremental_transcript_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plugin_data = tmp_path / "plugin_data"
            transcript = tmp_path / "transcript.jsonl"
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
                                "created_at": "2026-12-06T10:00:10Z",
                                "input_tokens": 4000,
                                "cache_read_tokens": 16000,
                                "output_tokens": 100,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            payload1 = {
                "conversationId": "conv-cursor-01",
                "transcriptPath": str(transcript),
                "invocationNum": 1,
            }
            resp1 = self._run_hook(
                json.dumps(payload1),
                env_extra={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual(resp1, {})

            state_path = plugin_data / "state" / "conv-cursor-01.json"
            state1 = json.loads(state_path.read_text(encoding="utf-8"))
            offset1 = state1["transcript_cursor"]["offset"]
            self.assertGreater(offset1, 0)
            self.assertEqual(state1["transcript_cursor"]["acc"]["invocations"], 1)

            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": 2,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-12-06T10:00:20Z",
                            "input_tokens": 2000,
                            "cache_read_tokens": 38000,
                            "output_tokens": 150,
                        }
                    )
                    + "\n"
                )

            payload2 = {
                "conversationId": "conv-cursor-01",
                "transcriptPath": str(transcript),
                "invocationNum": 3,
            }
            resp2 = self._run_hook(
                json.dumps(payload2),
                env_extra={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual(resp2, {})
            state2 = json.loads(state_path.read_text(encoding="utf-8"))
            offset2 = state2["transcript_cursor"]["offset"]
            self.assertGreater(offset2, offset1)
            self.assertEqual(state2["transcript_cursor"]["acc"]["invocations"], 2)

            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": 3,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-12-06T10:00:30Z",
                            "input_tokens": 10000,
                            "cache_read_tokens": 80000,
                            "output_tokens": 200,
                        }
                    )
                    + "\n"
                )

            payload3 = {
                "conversationId": "conv-cursor-01",
                "transcriptPath": str(transcript),
                "invocationNum": 4,
            }
            resp3 = self._run_hook(
                json.dumps(payload3),
                env_extra={"PLUGIN_DATA": str(plugin_data)},
            )
            step3 = resp3["injectSteps"][0]["systemMessage"]
            self.assertTrue(step3["systemMessage"].startswith("[harness] ctx=90.0k"))
            self.assertNotIn("metadata", step3)
            state3 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertGreater(state3["transcript_cursor"]["offset"], offset2)
            self.assertEqual(state3["last_alert_code"], "WARN_CTX")


if __name__ == "__main__":
    unittest.main()
