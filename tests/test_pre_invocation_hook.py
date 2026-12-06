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

    def test_hook_emits_ui_meter_with_empty_model_message(self) -> None:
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
            step = resp["injectSteps"][0]["systemMessage"]
            self.assertEqual(step["systemMessage"], "")
            self.assertIn("30.0k", step["metadata"]["user_markdown"])
            self.assertIn("90.0%", step["metadata"]["user_markdown"])

    def test_hook_fails_open_on_malformed_stdin(self) -> None:
        resp = self._run_hook("<<<NOT_JSON>>>")
        self.assertEqual(resp, {})


if __name__ == "__main__":
    unittest.main()
