"""Unit tests for agy-harness meter_core telemetry and guard logic."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

HOOKS_DIR = Path(__file__).resolve().parents[1] / "plugins" / "agy-harness" / "hooks"
sys.path.insert(0, str(HOOKS_DIR))

from meter_core import (  # noqa: E402
    DEFAULT_CONFIG,
    TranscriptMetrics,
    build_hook_response,
    evaluate_guard,
    parse_transcript,
)


def _write_jsonl(path: Path, rows: list[dict | str]) -> None:
    lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestMeterCore(unittest.TestCase):
    def test_parse_missing_file_returns_zero_metrics(self) -> None:
        m = parse_transcript(str(Path(tempfile.gettempdir()) / "nonexistent_transcript_12345.jsonl"))
        self.assertEqual(m.context_tokens, 0)
        self.assertEqual(m.invocations, 0)
        self.assertIsNone(m.latest_cache_hit_pct)

    def test_parse_transcript_real_shape_and_malformed_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "transcript.jsonl"
            _write_jsonl(
                p,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-06T10:00:00Z",
                    },
                    "{not valid json",
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-06T10:00:10Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 10000,
                        "cache_read_tokens": 0,
                        "output_tokens": 200,
                        "tool_calls": [{"name": "read_file"}],
                    },
                    {
                        "step_index": 2,
                        "type": "GENERIC",
                        "status": "ERROR",
                        "created_at": "2026-12-06T10:00:15Z",
                    },
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-06T10:00:30Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 2000,
                        "cache_read_tokens": 18000,
                        "output_tokens": 300,
                        "tool_calls": [{"name": "a"}, {"name": "b"}],
                    },
                    {
                        "step_index": 4,
                        "type": "GENERIC",
                        "status": "ERROR",
                        "created_at": "2026-12-06T10:01:00Z",
                    },
                    {
                        "step_index": 5,
                        "type": "GENERIC",
                        "status": "ERROR",
                        "created_at": "2026-12-06T10:01:30Z",
                    },
                ],
            )
            m = parse_transcript(str(p))
            self.assertEqual(m.user_turns, 1)
            self.assertEqual(m.invocations, 2)
            self.assertEqual(m.invocations_in_turn, 2)
            self.assertEqual(m.context_tokens, 20000)
            self.assertEqual(m.latest_cache_hit_pct, 90.0)
            self.assertEqual(m.total_uncached_input, 12000)
            self.assertEqual(m.total_cache_read, 18000)
            self.assertEqual(m.total_output, 500)
            self.assertEqual(m.overall_cache_hit_pct, 60.0)
            self.assertEqual(m.tool_calls, 3)
            self.assertEqual(m.consecutive_errors, 2)
            self.assertAlmostEqual(m.elapsed_sec, 90.0)
            self.assertEqual(m.model, "gemini-4-neon-high")

    def test_normal_state_keeps_model_message_empty_to_preserve_kv_cache(self) -> None:
        m = TranscriptMetrics(
            context_tokens=25000,
            latest_input_tokens=2500,
            latest_cache_read_tokens=22500,
            latest_cache_hit_pct=90.0,
            invocations=3,
            invocations_in_turn=3,
            tool_calls=5,
            elapsed_sec=45.0,
        )
        decision = evaluate_guard(m, invocation_num=3, config=DEFAULT_CONFIG, prev_state={})
        self.assertEqual(decision.model_message, "")
        self.assertIsNone(decision.alert_code)
        self.assertIn("25.0k", decision.ui_markdown)
        resp = build_hook_response(decision)
        step = resp["injectSteps"][0]["systemMessage"]
        self.assertEqual(step["systemMessage"], "")
        self.assertIn("25.0k", step["metadata"]["user_markdown"])

    def test_silent_on_non_sampled_normal_invocation(self) -> None:
        m = TranscriptMetrics(
            context_tokens=25000,
            latest_cache_hit_pct=90.0,
            invocations=2,
            invocations_in_turn=2,
        )
        decision = evaluate_guard(m, invocation_num=2, config=DEFAULT_CONFIG, prev_state={})
        self.assertEqual(build_hook_response(decision), {})

    def test_warn_critical_error_spin_and_cache_drop_triggers(self) -> None:
        cfg = dict(DEFAULT_CONFIG)

        d_warn = evaluate_guard(
            TranscriptMetrics(context_tokens=85000, latest_cache_hit_pct=80.0, invocations=4),
            invocation_num=2,
            config=cfg,
        )
        self.assertEqual(d_warn.alert_code, "WARN_CTX")
        self.assertEqual(d_warn.severity, "WARN")
        self.assertIn("85.0k", d_warn.model_message)
        self.assertIn("(`/iso`)", d_warn.ui_markdown)

        d_crit = evaluate_guard(
            TranscriptMetrics(context_tokens=145000, latest_cache_hit_pct=80.0, invocations=5),
            invocation_num=2,
            config=cfg,
        )
        self.assertEqual(d_crit.alert_code, "CRITICAL_CTX")
        self.assertEqual(d_crit.severity, "CRITICAL")
        self.assertIn("(`/handoff`)", d_crit.ui_markdown)

        d_err = evaluate_guard(
            TranscriptMetrics(context_tokens=30000, latest_cache_hit_pct=80.0, invocations=3, consecutive_errors=2),
            invocation_num=2,
            config=cfg,
        )
        self.assertEqual(d_err.alert_code, "ERROR_LOOP")

        d_spin = evaluate_guard(
            TranscriptMetrics(context_tokens=30000, latest_cache_hit_pct=80.0, invocations=12, invocations_in_turn=12, tool_calls=20),
            invocation_num=12,
            config=cfg,
        )
        self.assertEqual(d_spin.alert_code, "TURN_SPIN")
        self.assertIn("(`/iso`)", d_spin.ui_markdown)

        d_cache = evaluate_guard(
            TranscriptMetrics(context_tokens=30000, latest_cache_hit_pct=35.0, invocations=4, invocations_in_turn=2),
            invocation_num=2,
            config=cfg,
        )
        self.assertEqual(d_cache.alert_code, "CACHE_DROP")

    def test_cooldown_suppresses_repeat_warn_but_allows_escalation(self) -> None:
        cfg = dict(DEFAULT_CONFIG, cooldown_invocations=4)
        first = evaluate_guard(
            TranscriptMetrics(context_tokens=82000, latest_cache_hit_pct=85.0, invocations=5),
            invocation_num=2,
            config=cfg,
            prev_state={},
        )
        self.assertEqual(first.alert_code, "WARN_CTX")

        # Within cooldown (6 - 5 = 1 < 4) -> suppressed
        suppressed = evaluate_guard(
            TranscriptMetrics(context_tokens=90000, latest_cache_hit_pct=85.0, invocations=6),
            invocation_num=3,
            config=cfg,
            prev_state=first.next_state,
        )
        self.assertIsNone(suppressed.alert_code)
        self.assertEqual(suppressed.model_message, "")

        # Escalates WARN -> CRITICAL even within cooldown -> allowed immediately
        escalated = evaluate_guard(
            TranscriptMetrics(context_tokens=142000, latest_cache_hit_pct=85.0, invocations=7),
            invocation_num=4,
            config=cfg,
            prev_state=first.next_state,
        )
        self.assertEqual(escalated.alert_code, "CRITICAL_CTX")

        # After cooldown (9 - 5 = 4 >= 4) -> fires again
        after_cd = evaluate_guard(
            TranscriptMetrics(context_tokens=88000, latest_cache_hit_pct=85.0, invocations=9),
            invocation_num=2,
            config=cfg,
            prev_state=first.next_state,
        )
        self.assertEqual(after_cd.alert_code, "WARN_CTX")


if __name__ == "__main__":
    unittest.main()
