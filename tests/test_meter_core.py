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
    load_config,
    parse_transcript,
    parse_transcript_incremental,
    resolve_context_thresholds,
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
            self.assertEqual(m.consecutive_errors, 3)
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
        self.assertEqual(build_hook_response(decision), {})

        resp = build_hook_response(decision, emit_user_markdown=True)
        step = resp["injectSteps"][0]["systemMessage"]
        self.assertEqual(step["systemMessage"], "")
        self.assertIn("25.0k", step["metadata"]["user_markdown"])

    def test_build_hook_response_alert_and_emit_user_markdown_flag(self) -> None:
        d_warn = evaluate_guard(
            TranscriptMetrics(context_tokens=85000, latest_cache_hit_pct=80.0, invocations=4),
            invocation_num=2,
            config=DEFAULT_CONFIG,
        )
        self.assertEqual(d_warn.alert_code, "WARN_CTX")

        # Default (emit_user_markdown=False): plain systemMessage without metadata
        resp_default = build_hook_response(d_warn)
        step_default = resp_default["injectSteps"][0]["systemMessage"]
        self.assertEqual(step_default["systemMessage"], d_warn.model_message)
        self.assertNotIn("metadata", step_default)

        # Opt-in (emit_user_markdown=True) with ui_markdown present: includes metadata
        resp_ui = build_hook_response(d_warn, emit_user_markdown=True)
        step_ui = resp_ui["injectSteps"][0]["systemMessage"]
        self.assertEqual(step_ui["systemMessage"], d_warn.model_message)
        self.assertIn("WARN_CTX", step_ui["metadata"]["user_markdown"])

        # Opt-in with empty ui_markdown (e.g., invocations=0 + TURN_SPIN): omits metadata
        d_no_ui = evaluate_guard(
            TranscriptMetrics(context_tokens=0, invocations=0, invocations_in_turn=12),
            invocation_num=12,
            config=DEFAULT_CONFIG,
        )
        self.assertEqual(d_no_ui.alert_code, "TURN_SPIN")
        self.assertEqual(d_no_ui.ui_markdown, "")
        resp_no_ui = build_hook_response(d_no_ui, emit_user_markdown=True)
        step_no_ui = resp_no_ui["injectSteps"][0]["systemMessage"]
        self.assertEqual(step_no_ui["systemMessage"], d_no_ui.model_message)
        self.assertNotIn("metadata", step_no_ui)

    def test_load_config_validates_emit_user_markdown_boolean(self) -> None:
        self.assertFalse(DEFAULT_CONFIG["emit_user_markdown"])
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp)
            (plugin_data / "config.json").write_text(
                json.dumps({"emit_user_markdown": True}),
                encoding="utf-8",
            )
            cfg_true = load_config(str(plugin_data))
            self.assertTrue(cfg_true["emit_user_markdown"])

            (plugin_data / "config.json").write_text(
                json.dumps({"emit_user_markdown": "false"}),
                encoding="utf-8",
            )
            cfg_invalid = load_config(str(plugin_data))
            self.assertFalse(cfg_invalid["emit_user_markdown"])

    def test_silent_on_non_sampled_normal_invocation(self) -> None:
        m = TranscriptMetrics(
            context_tokens=25000,
            latest_cache_hit_pct=90.0,
            invocations=2,
            invocations_in_turn=2,
        )
        decision = evaluate_guard(m, invocation_num=2, config=DEFAULT_CONFIG, prev_state={})
        self.assertEqual(build_hook_response(decision), {})
        self.assertEqual(build_hook_response(decision, emit_user_markdown=True), {})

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

    def test_incremental_parsing_handles_partial_eof_and_truncation_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "transcript.jsonl"
            row1 = json.dumps(
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-06T10:00:00Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 5000,
                    "cache_read_tokens": 15000,
                    "output_tokens": 100,
                }
            )
            row2 = json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-06T10:00:10Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 2000,
                    "cache_read_tokens": 28000,
                    "output_tokens": 120,
                }
            )
            # Write row1 complete + row2 partial (no trailing newline yet)
            split_at = len(row2) // 2
            p.write_text(row1 + "\n" + row2[:split_at], encoding="utf-8")

            m1, cur1 = parse_transcript_incremental(str(p), prev_cursor=None)
            self.assertEqual(m1.invocations, 1)
            self.assertEqual(m1.context_tokens, 20000)

            # Finish writing row2 + newline -> should not skip partial line
            with p.open("a", encoding="utf-8") as fh:
                fh.write(row2[split_at:] + "\n")

            m2, cur2 = parse_transcript_incremental(str(p), prev_cursor=cur1)
            self.assertEqual(m2.invocations, 2)
            self.assertEqual(m2.context_tokens, 30000)

            # Truncate/rewrite file (e.g., compact) -> cursor resets cleanly
            _write_jsonl(
                p,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-06T11:00:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 4000,
                        "cache_read_tokens": 0,
                        "output_tokens": 50,
                    }
                ],
            )
            m3, _ = parse_transcript_incremental(str(p), prev_cursor=cur2)
            self.assertEqual(m3.invocations, 1)
            self.assertEqual(m3.context_tokens, 4000)

    def test_incremental_parsing_detects_same_prefix_midfile_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "transcript.jsonl"
            header = {
                "step_index": 0,
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-06T10:00:00Z",
                "padding": "x" * 260,
            }
            row_a = {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T10:00:10Z",
                "input_tokens": 1000,
                "cache_read_tokens": 0,
                "output_tokens": 50,
            }
            row_b = {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T10:00:10Z",
                "input_tokens": 9000,
                "cache_read_tokens": 0,
                "output_tokens": 50,
            }
            _write_jsonl(p, [header, row_a])
            m1, cur1 = parse_transcript_incremental(str(p), prev_cursor=None)
            self.assertEqual(m1.context_tokens, 1000)

            _write_jsonl(p, [header, row_b])
            m2, _ = parse_transcript_incremental(str(p), prev_cursor=cur1)
            self.assertEqual(m2.context_tokens, 9000)

    def test_model_thresholds_override_and_fallback(self) -> None:
        cfg = dict(
            DEFAULT_CONFIG,
            model_thresholds={
                "gemini": {"warn_context_tokens": 120000, "critical_context_tokens": 200000},
                "gemini-4-neon-high": {"warn_context_tokens": 150000, "critical_context_tokens": 250000},
            },
        )
        self.assertEqual(resolve_context_thresholds("gemini-4-neon-high", cfg), (150000, 250000))
        self.assertEqual(resolve_context_thresholds("gemini-3-flash", cfg), (120000, 200000))
        self.assertEqual(resolve_context_thresholds("unknown-model", cfg), (80000, 140000))

        # 130k should be silent on gemini-4-neon-high (warn=150k), but WARN on unknown (warn=80k)
        d_neon = evaluate_guard(
            TranscriptMetrics(
                context_tokens=130000,
                latest_cache_hit_pct=90.0,
                invocations=4,
                model="gemini-4-neon-high",
            ),
            invocation_num=2,
            config=cfg,
        )
        self.assertIsNone(d_neon.alert_code)

        d_other = evaluate_guard(
            TranscriptMetrics(
                context_tokens=130000,
                latest_cache_hit_pct=90.0,
                invocations=4,
                model="other-model",
            ),
            invocation_num=2,
            config=cfg,
        )
        self.assertEqual(d_other.alert_code, "WARN_CTX")

    def test_cache_drop_suppresses_model_switch_and_input_dilution_and_uses_neutral_text(self) -> None:
        cfg = dict(DEFAULT_CONFIG)

        # Model switched -> suppress CACHE_DROP
        d_switch = evaluate_guard(
            TranscriptMetrics(
                context_tokens=30000,
                latest_input_tokens=30000,
                latest_cache_read_tokens=0,
                latest_cache_hit_pct=0.0,
                invocations=4,
                model_switched=True,
            ),
            invocation_num=2,
            config=cfg,
        )
        self.assertIsNone(d_switch.alert_code)

        # Prefix cache_read stayed >= previous step (only diluted by big new input) -> suppress
        d_diluted = evaluate_guard(
            TranscriptMetrics(
                context_tokens=40000,
                latest_input_tokens=28000,
                latest_cache_read_tokens=12000,
                prev_cache_read_tokens=10000,
                latest_cache_hit_pct=30.0,
                invocations=4,
            ),
            invocation_num=2,
            config=cfg,
        )
        self.assertIsNone(d_diluted.alert_code)

        # Genuine drop -> triggers with neutral diagnostic wording
        d_drop = evaluate_guard(
            TranscriptMetrics(
                context_tokens=40000,
                latest_input_tokens=35000,
                latest_cache_read_tokens=5000,
                prev_cache_read_tokens=30000,
                latest_cache_hit_pct=12.5,
                invocations=4,
            ),
            invocation_num=2,
            config=cfg,
        )
        self.assertEqual(d_drop.alert_code, "CACHE_DROP")
        self.assertNotIn("Prefix cache thrashing detected", d_drop.model_message)
        self.assertIn("Possible causes:", d_drop.model_message)

    def test_error_loop_tracks_errors_across_planner_responses_and_nonzero_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "transcript.jsonl"
            _write_jsonl(
                p,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-06T10:00:00Z"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-06T10:00:05Z", "input_tokens": 5000, "cache_read_tokens": 0, "output_tokens": 50},
                    {"step_index": 2, "type": "GENERIC", "status": "ERROR", "created_at": "2026-12-06T10:00:06Z"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-06T10:00:10Z", "input_tokens": 1000, "cache_read_tokens": 5000, "output_tokens": 50},
                    {
                        "step_index": 4,
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-12-06T10:00:12Z",
                        "content": "Created At: 2026-12-06T10:00:12Z\nCommand exited with code 1.\n\nCommand output:\nboom\n",
                    },
                ],
            )
            m_err = parse_transcript(str(p))
            self.assertEqual(m_err.consecutive_errors, 2)
            d_err = evaluate_guard(m_err, invocation_num=2, config=DEFAULT_CONFIG)
            self.assertEqual(d_err.alert_code, "ERROR_LOOP")

            # Reading a file containing 'Command exited with code 1' must NOT increment errors,
            # and a successful GENERIC DONE row resets consecutive_errors to 0.
            with p.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": 5,
                            "type": "GENERIC",
                            "status": "DONE",
                            "created_at": "2026-12-06T10:00:15Z",
                            "content": "Created At: 2026-12-06T10:00:15Z\nShowing lines 1-2 of 2\nCommand output:\nCommand exited with code 1.\n",
                        }
                    )
                    + "\n"
                )
            m_ok = parse_transcript(str(p))
            self.assertEqual(m_ok.consecutive_errors, 0)

            # USER_INPUT also resets consecutive_errors across turns
            _write_jsonl(
                p,
                [
                    {"step_index": 0, "type": "GENERIC", "status": "ERROR", "created_at": "2026-12-06T10:00:00Z"},
                    {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-06T10:00:10Z"},
                ],
            )
            self.assertEqual(parse_transcript(str(p)).consecutive_errors, 0)

    def test_evaluate_guard_clears_alert_state_on_recovery(self) -> None:
        cfg = dict(DEFAULT_CONFIG, cooldown_invocations=4)
        tripped = evaluate_guard(
            TranscriptMetrics(context_tokens=30000, latest_cache_hit_pct=85.0, invocations=3, consecutive_errors=2),
            invocation_num=2,
            config=cfg,
            prev_state={},
        )
        self.assertEqual(tripped.alert_code, "ERROR_LOOP")
        self.assertEqual(tripped.next_state.get("last_alert_code"), "ERROR_LOOP")

        recovered = evaluate_guard(
            TranscriptMetrics(context_tokens=32000, latest_cache_hit_pct=85.0, invocations=4, consecutive_errors=0),
            invocation_num=3,
            config=cfg,
            prev_state=tripped.next_state,
        )
        self.assertIsNone(recovered.alert_code)
        self.assertTrue(recovered.state_changed)
        self.assertNotIn("last_alert_code", recovered.next_state)
        self.assertNotIn("last_alert_severity", recovered.next_state)
        self.assertNotIn("last_alert_step", recovered.next_state)

        # Subsequent recurrence fires immediately instead of being blocked by stale cooldown
        re_tripped = evaluate_guard(
            TranscriptMetrics(context_tokens=33000, latest_cache_hit_pct=85.0, invocations=5, consecutive_errors=2),
            invocation_num=4,
            config=cfg,
            prev_state=recovered.next_state,
        )
        self.assertEqual(re_tripped.alert_code, "ERROR_LOOP")

    def test_default_model_thresholds_and_load_config_isolation(self) -> None:
        self.assertEqual(resolve_context_thresholds("gemini-4-neon-high", DEFAULT_CONFIG), (120000, 200000))
        self.assertEqual(resolve_context_thresholds("claude-sonnet-4", DEFAULT_CONFIG), (80000, 140000))
        self.assertEqual(resolve_context_thresholds("gpt-4o", DEFAULT_CONFIG), (70000, 110000))
        self.assertEqual(resolve_context_thresholds("unknown-model", DEFAULT_CONFIG), (80000, 140000))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(tmp)
            cfg["model_thresholds"]["gemini"]["warn_context_tokens"] = 999
            self.assertEqual(DEFAULT_CONFIG["model_thresholds"]["gemini"]["warn_context_tokens"], 120000)


if __name__ == "__main__":
    unittest.main()
