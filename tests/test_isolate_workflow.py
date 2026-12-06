"""Unit tests for plugins/agy-harness/workflows/isolate.py."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import io
import json
from pathlib import Path
from typing import Any
import unittest

WORKFLOW_PATH = (
    Path(__file__).resolve().parents[1]
    / "plugins"
    / "agy-harness"
    / "workflows"
    / "isolate.py"
)


async def _run_workflow_script(args: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    source = WORKFLOW_PATH.read_text(encoding="utf-8")
    code = compile(source, str(WORKFLOW_PATH), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    recorded_calls: list[dict[str, Any]] = []
    step_counter = 0

    def fake_agent(
        *,
        prompt: str,
        schema: dict[str, Any],
        role: str,
        type_name: str,
        workspace: str,
        model: str,
    ):
        async def _coro():
            nonlocal step_counter
            step_counter += 1
            idx = step_counter
            recorded_calls.append(
                {
                    "idx": idx,
                    "role": role,
                    "prompt": prompt,
                    "schema": schema,
                    "type_name": type_name,
                    "workspace": workspace,
                    "model": model,
                }
            )
            return {"summary": f"out-{idx}", "findings": [f"f-{idx}"], "files": [f"file-{idx}.py"]}

        return _coro()

    async def fake_parallel(items, fn):
        return await asyncio.gather(*(fn(item) for item in items))

    async def fake_pipeline(items, fn):
        out = []
        for item in items:
            out.append(await fn(item))
        return out

    ns: dict[str, Any] = {
        "args": args,
        "agent": fake_agent,
        "parallel": fake_parallel,
        "pipeline": fake_pipeline,
        "phase": lambda name: None,
    }
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        maybe_coro = eval(code, ns, ns)
        if asyncio.iscoroutine(maybe_coro):
            await maybe_coro
    return recorded_calls, buf.getvalue()


class TestIsolateWorkflow(unittest.TestCase):
    def test_parallel_mode_runs_all_tasks_and_prints_json(self) -> None:
        calls, stdout = asyncio.run(
            _run_workflow_script(
                {
                    "mode": "parallel",
                    "tasks": [
                        {"role": "A", "prompt": "Check A"},
                        {"role": "B", "prompt": "Check B", "model": "pro"},
                    ],
                }
            )
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual([c["role"] for c in calls], ["A", "B"])
        self.assertEqual(calls[1]["model"], "pro")
        parsed = json.loads(stdout)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["summary"], "out-1")

    def test_pipeline_mode_forwards_prev_result_and_supports_placeholder_and_schema(self) -> None:
        custom_schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
        calls, stdout = asyncio.run(
            _run_workflow_script(
                {
                    "mode": "pipeline",
                    "tasks": [
                        {"role": "Discover", "prompt": "Find target files"},
                        {"role": "Analyze", "prompt": "Inspect findings"},
                        {
                            "role": "Verify",
                            "prompt": "Verify using {prev}",
                            "schema": custom_schema,
                        },
                    ],
                }
            )
        )
        self.assertEqual(len(calls), 3)
        self.assertNotIn("Previous Step Result", calls[0]["prompt"])
        self.assertIn("Previous Step Result (step 1: Discover)", calls[1]["prompt"])
        self.assertIn('"summary": "out-1"', calls[1]["prompt"])

        # {prev} placeholder replaces inline without appending duplicate section
        self.assertIn('Verify using {"summary": "out-2"', calls[2]["prompt"])
        self.assertNotIn("Previous Step Result", calls[2]["prompt"])
        self.assertEqual(calls[2]["schema"], custom_schema)

        parsed = json.loads(stdout)
        self.assertEqual(len(parsed), 3)


if __name__ == "__main__":
    unittest.main()
