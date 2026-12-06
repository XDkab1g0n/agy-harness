"""Pure-stdlib telemetry parser and context/KV-cache guard for agy-harness."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

CURSOR_VERSION = 2

DEFAULT_CONFIG: dict[str, Any] = {
    "warn_context_tokens": 80000,
    "critical_context_tokens": 140000,
    "low_cache_hit_pct": 50.0,
    "high_invocations_in_turn": 12,
    "consecutive_errors_warn": 2,
    "cooldown_invocations": 4,
    "ui_every_n": 3,
    "emit_user_markdown": False,
    "model_thresholds": {
        "gemini": {"warn_context_tokens": 120000, "critical_context_tokens": 200000},
        "claude": {"warn_context_tokens": 80000, "critical_context_tokens": 140000},
        "gpt-4o": {"warn_context_tokens": 70000, "critical_context_tokens": 110000},
    },
}

SEVERITY_RANK: dict[str, int] = {
    "NONE": 0,
    "INFO": 1,
    "WARN": 2,
    "CRITICAL": 3,
}


@dataclass(frozen=True)
class TranscriptMetrics:
    """Aggregated token, cache, error, and timing metrics from transcript.jsonl."""

    context_tokens: int = 0
    latest_input_tokens: int = 0
    latest_cache_read_tokens: int = 0
    latest_cache_hit_pct: float | None = None
    total_uncached_input: int = 0
    total_cache_read: int = 0
    total_output: int = 0
    overall_cache_hit_pct: float | None = None
    invocations: int = 0
    invocations_in_turn: int = 0
    user_turns: int = 0
    tool_calls: int = 0
    consecutive_errors: int = 0
    elapsed_sec: float = 0.0
    model: str = ""
    prev_cache_read_tokens: int = 0
    model_switched: bool = False


@dataclass(frozen=True)
class GuardDecision:
    """Output decision for PreInvocation hook injection and state persistence."""

    ui_markdown: str
    model_message: str
    alert_code: str | None
    severity: str
    next_state: dict[str, Any]
    state_changed: bool


def load_config(plugin_data_dir: str | None = None) -> dict[str, Any]:
    """Load default config overlaid with optional PLUGIN_DATA, plugin, or repo config.json."""
    cfg = dict(DEFAULT_CONFIG)
    cfg["model_thresholds"] = {
        k: dict(v) for k, v in DEFAULT_CONFIG["model_thresholds"].items()
    }
    candidates: list[Path] = []
    if plugin_data_dir:
        candidates.append(Path(plugin_data_dir) / "config.json")
    candidates.append(Path(__file__).resolve().parents[1] / "config.json")
    candidates.append(
        Path.home() / ".gemini" / "antigravity" / "scratch" / "agy-harness" / "config.json"
    )
    repo_root = Path(__file__).resolve().parents[3]
    if (repo_root / "config.example.json").is_file() or (
        repo_root / "scripts" / "install_plugin.py"
    ).is_file():
        candidates.append(repo_root / "config.json")

    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            for key in DEFAULT_CONFIG:
                if key in raw and raw[key] is not None:
                    if key == "model_thresholds":
                        if isinstance(raw[key], dict):
                            cfg[key] = {
                                str(k): dict(v)
                                for k, v in raw[key].items()
                                if isinstance(v, dict)
                            }
                    elif key == "emit_user_markdown":
                        if isinstance(raw[key], bool):
                            cfg[key] = raw[key]
                    else:
                        cfg[key] = raw[key]
            break
    return cfg


def resolve_context_thresholds(model: str, config: dict[str, Any]) -> tuple[int, int]:
    """Resolve (warn_tokens, critical_tokens) using optional model_thresholds overrides."""
    warn = int(config["warn_context_tokens"])
    crit = int(config["critical_context_tokens"])
    overrides = config.get("model_thresholds")
    if not model or not isinstance(overrides, dict):
        return warn, crit

    model_l = model.lower()
    matches: list[tuple[str, dict[str, Any]]] = []
    for pattern, entry in overrides.items():
        if not isinstance(pattern, str) or not pattern or not isinstance(entry, dict):
            continue
        pat_l = pattern.lower()
        if fnmatch.fnmatch(model_l, pat_l) or pat_l in model_l:
            matches.append((pattern, entry))

    if not matches:
        return warn, crit

    _, best = max(matches, key=lambda item: (len(item[0]), item[0]))
    if best.get("warn_context_tokens") is not None:
        warn = int(best["warn_context_tokens"])
    if best.get("critical_context_tokens") is not None:
        crit = int(best["critical_context_tokens"])
    return warn, crit


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _new_accumulators() -> dict[str, Any]:
    return {
        "latest_input": 0,
        "latest_cache_read": 0,
        "prev_cache_read": 0,
        "total_uncached": 0,
        "total_cache_read": 0,
        "total_output": 0,
        "invocations": 0,
        "invocations_in_turn": 0,
        "user_turns": 0,
        "tool_calls": 0,
        "consecutive_errors": 0,
        "model": "",
        "model_switched": False,
        "first_ts": None,
        "last_ts": None,
    }


_NONZERO_EXIT_RE = re.compile(r"(?m)^Command exited with code [1-9]\d*\.?$")


def _is_nonzero_command_exit(row: dict[str, Any]) -> bool:
    """Detect non-zero exit codes in GENERIC command output headers without scanning user stdout/files."""
    if row.get("type") != "GENERIC":
        return False
    content = row.get("content")
    if not isinstance(content, str) or not content.startswith("Created At: "):
        return False
    header = content.split("\nCommand output:", 1)[0][:600]
    return bool(_NONZERO_EXIT_RE.search(header))


def _apply_transcript_row(acc: dict[str, Any], row: dict[str, Any]) -> None:
    ts = _parse_iso_timestamp(row.get("created_at"))
    if ts is not None:
        iso_ts = ts.isoformat()
        if acc["first_ts"] is None:
            acc["first_ts"] = iso_ts
        acc["last_ts"] = iso_ts

    row_type = row.get("type")
    status = row.get("status")

    if row_type == "USER_INPUT":
        acc["user_turns"] += 1
        acc["invocations_in_turn"] = 0
        acc["consecutive_errors"] = 0
    elif row_type == "PLANNER_RESPONSE":
        acc["invocations"] += 1
        acc["invocations_in_turn"] += 1
        in_tok = _as_int(row.get("input_tokens"))
        cache_tok = _as_int(row.get("cache_read_tokens"))
        out_tok = _as_int(row.get("output_tokens"))
        acc["prev_cache_read"] = acc["latest_cache_read"]
        acc["latest_input"] = in_tok
        acc["latest_cache_read"] = cache_tok
        acc["total_uncached"] += in_tok
        acc["total_cache_read"] += cache_tok
        acc["total_output"] += out_tok
        row_model = row.get("model")
        if isinstance(row_model, str) and row_model:
            prev_model = acc["model"]
            acc["model_switched"] = bool(prev_model and row_model != prev_model)
            acc["model"] = row_model
        else:
            acc["model_switched"] = False
        calls = row.get("tool_calls")
        if isinstance(calls, list):
            acc["tool_calls"] += len(calls)

    if status == "ERROR" or _is_nonzero_command_exit(row):
        acc["consecutive_errors"] += 1
    elif status == "DONE" and row_type not in (
        "USER_INPUT",
        "PLANNER_RESPONSE",
        "SYSTEM_MESSAGE",
    ):
        acc["consecutive_errors"] = 0


def _metrics_from_accumulators(acc: dict[str, Any]) -> TranscriptMetrics:
    latest_input = int(acc["latest_input"])
    latest_cache_read = int(acc["latest_cache_read"])
    total_uncached = int(acc["total_uncached"])
    total_cache_read = int(acc["total_cache_read"])

    context_tokens = latest_input + latest_cache_read
    latest_cache_hit_pct = (
        round((latest_cache_read / context_tokens) * 100.0, 1)
        if context_tokens > 0
        else None
    )
    total_in = total_uncached + total_cache_read
    overall_cache_hit_pct = (
        round((total_cache_read / total_in) * 100.0, 1) if total_in > 0 else None
    )
    first_ts = _parse_iso_timestamp(acc.get("first_ts"))
    last_ts = _parse_iso_timestamp(acc.get("last_ts"))
    elapsed_sec = (
        max(0.0, (last_ts - first_ts).total_seconds())
        if first_ts is not None and last_ts is not None
        else 0.0
    )

    return TranscriptMetrics(
        context_tokens=context_tokens,
        latest_input_tokens=latest_input,
        latest_cache_read_tokens=latest_cache_read,
        latest_cache_hit_pct=latest_cache_hit_pct,
        total_uncached_input=total_uncached,
        total_cache_read=total_cache_read,
        total_output=int(acc["total_output"]),
        overall_cache_hit_pct=overall_cache_hit_pct,
        invocations=int(acc["invocations"]),
        invocations_in_turn=int(acc["invocations_in_turn"]),
        user_turns=int(acc["user_turns"]),
        tool_calls=int(acc["tool_calls"]),
        consecutive_errors=int(acc["consecutive_errors"]),
        elapsed_sec=elapsed_sec,
        model=str(acc.get("model") or ""),
        prev_cache_read_tokens=int(acc.get("prev_cache_read", 0)),
        model_switched=bool(acc.get("model_switched", False)),
    )


def parse_transcript_incremental(
    transcript_path: str,
    prev_cursor: dict[str, Any] | None = None,
    *,
    allow_partial_eof: bool = False,
) -> tuple[TranscriptMetrics, dict[str, Any] | None]:
    """Incrementally parse transcript.jsonl using a byte-offset cursor with truncation reset."""
    if not transcript_path:
        return TranscriptMetrics(), None
    path = Path(transcript_path)
    if not path.is_file():
        return TranscriptMetrics(), None

    try:
        resolved_path = str(path.resolve())
        with path.open("rb") as fh:
            st_size = os.fstat(fh.fileno()).st_size
            head_hash = hashlib.sha256(fh.read(256)).hexdigest()

            acc = _new_accumulators()
            offset = 0
            prev_offset = prev_cursor.get("offset") if isinstance(prev_cursor, dict) else None
            prev_tail_hash = prev_cursor.get("tail_hash") if isinstance(prev_cursor, dict) else None
            if (
                isinstance(prev_cursor, dict)
                and prev_cursor.get("version") == CURSOR_VERSION
                and prev_cursor.get("path") == resolved_path
                and prev_cursor.get("head_hash") == head_hash
                and isinstance(prev_offset, int)
                and 0 <= prev_offset <= st_size
                and isinstance(prev_cursor.get("acc"), dict)
            ):
                tail_ok = True
                if prev_offset > 0:
                    tail_start = max(0, prev_offset - 256)
                    fh.seek(tail_start)
                    actual_tail_hash = hashlib.sha256(
                        fh.read(prev_offset - tail_start)
                    ).hexdigest()
                    tail_ok = actual_tail_hash == prev_tail_hash
                if tail_ok:
                    saved_acc = prev_cursor["acc"]
                    for key, default_val in acc.items():
                        acc[key] = saved_acc[key] if key in saved_acc else default_val
                    offset = prev_offset

            fh.seek(offset)
            while True:
                raw_line = fh.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n") and not allow_partial_eof:
                    break
                offset += len(raw_line)
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    _apply_transcript_row(acc, row)

            tail_hash = ""
            if offset > 0:
                tail_start = max(0, offset - 256)
                fh.seek(tail_start)
                tail_hash = hashlib.sha256(fh.read(offset - tail_start)).hexdigest()
    except OSError:
        return TranscriptMetrics(), None

    cursor = {
        "version": CURSOR_VERSION,
        "path": resolved_path,
        "head_hash": head_hash,
        "tail_hash": tail_hash,
        "offset": offset,
        "acc": acc,
    }
    return _metrics_from_accumulators(acc), cursor


def parse_transcript(transcript_path: str) -> TranscriptMetrics:
    """Parse Antigravity transcript.jsonl line-by-line into TranscriptMetrics."""
    metrics, _ = parse_transcript_incremental(
        transcript_path,
        prev_cursor=None,
        allow_partial_eof=True,
    )
    return metrics


def _fmt_tokens_k(tokens: int) -> str:
    return f"{tokens / 1000.0:.1f}k"


def _fmt_duration(seconds: float) -> str:
    total = int(round(max(0.0, seconds)))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def _detect_trigger(
    metrics: TranscriptMetrics,
    invocation_num: int,
    config: dict[str, Any],
) -> tuple[str | None, str, str]:
    """Return (alert_code, severity, model_message) in priority order."""
    ctx_k = f"{metrics.context_tokens / 1000.0:.1f}"
    cache_s = (
        f"{metrics.latest_cache_hit_pct:.1f}"
        if metrics.latest_cache_hit_pct is not None
        else "n/a"
    )
    turn_inv = max(invocation_num, metrics.invocations_in_turn)
    warn_ctx, crit_ctx = resolve_context_thresholds(metrics.model, config)

    if metrics.context_tokens >= crit_ctx:
        return (
            "CRITICAL_CTX",
            "CRITICAL",
            (
                f"[harness] CRITICAL ctx={ctx_k}k (cache={cache_s}%). "
                "Checkpoint concise state to disk and isolate/reset remaining work to prevent context rot."
            ),
        )

    if metrics.context_tokens >= warn_ctx:
        return (
            "WARN_CTX",
            "WARN",
            (
                f"[harness] ctx={ctx_k}k (cache={cache_s}%). "
                "Attention budget tightening: isolate noisy subtasks or checkpoint state to disk."
            ),
        )

    if metrics.consecutive_errors >= int(config["consecutive_errors_warn"]):
        return (
            "ERROR_LOOP",
            "WARN",
            (
                f"[harness] {metrics.consecutive_errors} consecutive errors. "
                "Stop repeating similar attempts; verify underlying assumptions directly."
            ),
        )

    if turn_inv >= int(config["high_invocations_in_turn"]):
        return (
            "TURN_SPIN",
            "WARN",
            (
                f"[harness] turn_inv={turn_inv} (tools={metrics.tool_calls}). "
                "Batch operations in one script or isolate noisy exploration."
            ),
        )

    if (
        metrics.invocations >= 3
        and metrics.context_tokens >= 20000
        and metrics.latest_cache_hit_pct is not None
        and metrics.latest_cache_hit_pct < float(config["low_cache_hit_pct"])
        and not metrics.model_switched
        and not (
            metrics.prev_cache_read_tokens > 0
            and metrics.latest_cache_read_tokens >= metrics.prev_cache_read_tokens
        )
    ):
        return (
            "CACHE_DROP",
            "WARN",
            (
                f"[harness] low cache_hit={cache_s}% (ctx={ctx_k}k). "
                "Possible causes: cache TTL expiry, large new input, or prefix change; prefer append-only turns."
            ),
        )

    return None, "NONE", ""


def evaluate_guard(
    metrics: TranscriptMetrics,
    invocation_num: int,
    config: dict[str, Any],
    prev_state: dict[str, Any] | None = None,
) -> GuardDecision:
    """Evaluate telemetry thresholds, apply cooldown discipline, and format UI/model outputs."""
    state = dict(prev_state or {})
    step_counter = metrics.invocations if metrics.invocations > 0 else max(0, invocation_num)

    raw_code, raw_severity, raw_msg = _detect_trigger(metrics, invocation_num, config)
    emit_alert = False
    cooldown = max(1, int(config["cooldown_invocations"]))

    if raw_code is not None:
        last_step = state.get("last_alert_step")
        last_sev = str(state.get("last_alert_severity", "NONE"))
        if not isinstance(last_step, int):
            emit_alert = True
        else:
            escalated = SEVERITY_RANK.get(raw_severity, 0) > SEVERITY_RANK.get(last_sev, 0)
            cooled_down = (step_counter - last_step) >= cooldown
            if escalated or cooled_down:
                emit_alert = True

    active_code = raw_code if emit_alert else None
    active_severity = raw_severity if emit_alert else "NONE"
    model_message = raw_msg if emit_alert else ""

    next_state = dict(state)
    state_changed = False
    if raw_code is None:
        for alert_key in ("last_alert_step", "last_alert_severity", "last_alert_code"):
            if alert_key in next_state:
                del next_state[alert_key]
                state_changed = True
    elif emit_alert:
        next_state["last_alert_step"] = step_counter
        next_state["last_alert_severity"] = active_severity
        next_state["last_alert_code"] = active_code
        state_changed = True

    ui_every_n = max(1, int(config["ui_every_n"]))
    show_ui = metrics.invocations > 0 and (
        emit_alert or invocation_num <= 1 or (invocation_num % ui_every_n == 0)
    )

    ui_markdown = ""
    if show_ui:
        cache_str = (
            f"{metrics.latest_cache_hit_pct:.1f}%"
            if metrics.latest_cache_hit_pct is not None
            else "n/a"
        )
        badge = (
            f"`[meter]` ctx **{_fmt_tokens_k(metrics.context_tokens)}**"
            f" · cache **{cache_str}**"
            f" · inv **{metrics.invocations}**"
            f" · tools **{metrics.tool_calls}**"
            f" · **{_fmt_duration(metrics.elapsed_sec)}**"
        )
        if active_code == "CRITICAL_CTX":
            badge += " · **CRITICAL_CTX** (`/handoff`)"
        elif active_code in ("WARN_CTX", "TURN_SPIN"):
            badge += f" · **{active_code}** (`/iso`)"
        elif active_code:
            badge += f" · **{active_code}**"
        ui_markdown = badge

    return GuardDecision(
        ui_markdown=ui_markdown,
        model_message=model_message,
        alert_code=active_code,
        severity=active_severity,
        next_state=next_state,
        state_changed=state_changed,
    )


def build_hook_response(
    decision: GuardDecision,
    *,
    emit_user_markdown: bool = False,
) -> dict[str, Any]:
    """Build Antigravity PreInvocation JSON response; returns {} when silent."""
    if emit_user_markdown:
        if not decision.ui_markdown and not decision.model_message:
            return {}
        step: dict[str, Any] = {"systemMessage": decision.model_message}
        if decision.ui_markdown:
            step["metadata"] = {"user_markdown": decision.ui_markdown}
        return {"injectSteps": [{"systemMessage": step}]}

    if not decision.model_message:
        return {}
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": decision.model_message,
                }
            }
        ]
    }


def _state_file_path(conversation_id: str, plugin_data_dir: str | None = None) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", conversation_id or "default")
    base = (
        Path(plugin_data_dir) / "state"
        if plugin_data_dir
        else Path(tempfile.gettempdir()) / "agy-harness-state"
    )
    return base / f"{safe_id}.json"


def load_state(conversation_id: str, plugin_data_dir: str | None = None) -> dict[str, Any]:
    """Load persisted cooldown state for a conversation."""
    path = _state_file_path(conversation_id, plugin_data_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(
    conversation_id: str,
    state: dict[str, Any],
    plugin_data_dir: str | None = None,
) -> None:
    """Persist per-conversation state atomically."""
    path = _state_file_path(conversation_id, plugin_data_dir)
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(json.dumps(state))
            tmp.flush()
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def metrics_to_dict(metrics: TranscriptMetrics) -> dict[str, Any]:
    """Serialize TranscriptMetrics for diagnostics or tests."""
    return asdict(metrics)
