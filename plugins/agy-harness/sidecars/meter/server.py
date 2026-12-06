"""Pure-stdlib Antigravity Sidecar web server for live AGY Meter telemetry."""

from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import sys
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

HOOKS_DIR = Path(__file__).resolve().parents[2] / "hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

from meter_core import (  # noqa: E402
    _detect_trigger,
    load_config,
    load_state,
    metrics_to_dict,
    parse_transcript_incremental,
    resolve_context_thresholds,
)

SIDECAR_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = SIDECAR_DIR / "index.html"
VALID_CONV_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _is_valid_conv_id(conv_id: str) -> bool:
    if not isinstance(conv_id, str) or not conv_id:
        return False
    if conv_id in (".", "..") or ".." in conv_id:
        return False
    return bool(VALID_CONV_ID_RE.match(conv_id))


def _resolve_app_data_dir(override: Path | None = None) -> Path:
    if override is not None:
        return override
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".gemini" / "antigravity"


def _resolve_plugin_data_dir(app_data_dir: Path, override: Path | None = None) -> Path:
    if override is not None:
        return override
    env_dir = os.environ.get("PLUGIN_DATA", "").strip()
    if env_dir:
        return Path(env_dir)
    return app_data_dir / "plugin_data" / "agy-harness"


def _find_transcript(app_data_dir: Path, conv_id: str) -> Path | None:
    if not _is_valid_conv_id(conv_id):
        return None
    logs_dir = app_data_dir / "brain" / conv_id / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        candidate = logs_dir / name
        if candidate.is_file():
            return candidate
    return None


def _list_recent_conversations(
    app_data_dir: Path,
    plugin_data_dir: Path,
    limit: int = 12,
) -> list[dict[str, Any]]:
    entries: dict[str, float] = {}
    state_dir = plugin_data_dir / "state"
    if state_dir.is_dir():
        try:
            for item in state_dir.glob("*.json"):
                cid = item.stem
                if _is_valid_conv_id(cid):
                    try:
                        entries[cid] = item.stat().st_mtime
                    except OSError:
                        continue
        except OSError:
            pass

    brain_dir = app_data_dir / "brain"
    if brain_dir.is_dir():
        try:
            for item in brain_dir.iterdir():
                if not item.is_dir() or item.name.startswith("."):
                    continue
                cid = item.name
                if not _is_valid_conv_id(cid):
                    continue
                transcript = _find_transcript(app_data_dir, cid)
                if transcript is not None:
                    try:
                        t_mtime = transcript.stat().st_mtime
                        entries[cid] = max(entries.get(cid, 0.0), t_mtime)
                    except OSError:
                        continue
        except OSError:
            pass

    ordered = sorted(entries.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [
        {
            "id": cid,
            "mtime": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
        }
        for cid, mtime in ordered
    ]


def collect_meter_snapshot(
    conv_id: str | None,
    *,
    app_data_dir: Path,
    plugin_data_dir: Path,
    cursor_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
    cursor_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    """Collect current transcript telemetry, thresholds, and alert state for a conversation."""
    recent = _list_recent_conversations(app_data_dir, plugin_data_dir)
    requested = (conv_id or "").strip()
    if requested:
        if not _is_valid_conv_id(requested):
            return {"ok": False, "error": "Invalid conversationId"}
        target_id = requested
    else:
        env_conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        if _is_valid_conv_id(env_conv):
            target_id = env_conv
        elif recent:
            target_id = str(recent[0]["id"])
        else:
            target_id = ""

    config = load_config(str(plugin_data_dir))
    state = load_state(target_id, str(plugin_data_dir)) if target_id else {}

    transcript_path = _find_transcript(app_data_dir, target_id) if target_id else None
    if transcript_path is None and isinstance(state.get("transcript_cursor"), dict):
        cursor_path = state["transcript_cursor"].get("path")
        if isinstance(cursor_path, str) and cursor_path:
            p = Path(cursor_path)
            if p.is_file():
                transcript_path = p

    if transcript_path is not None:
        resolved_str = str(transcript_path.resolve())
        cache_key = (target_id, resolved_str)
        prev_cursor: dict[str, Any] | None = None
        if cursor_cache is not None:
            if cursor_lock is not None:
                with cursor_lock:
                    prev_cursor = cursor_cache.get(cache_key)
            else:
                prev_cursor = cursor_cache.get(cache_key)
        if prev_cursor is None and isinstance(state.get("transcript_cursor"), dict):
            state_cursor = state["transcript_cursor"]
            if state_cursor.get("path") == resolved_str:
                prev_cursor = state_cursor

        metrics, next_cursor = parse_transcript_incremental(
            resolved_str,
            prev_cursor=prev_cursor,
        )
        if cursor_cache is not None and next_cursor is not None:
            if cursor_lock is not None:
                with cursor_lock:
                    cursor_cache[cache_key] = next_cursor
            else:
                cursor_cache[cache_key] = next_cursor
    else:
        metrics, _ = parse_transcript_incremental("", prev_cursor=None)

    warn_ctx, crit_ctx = resolve_context_thresholds(metrics.model, config)
    live_code, live_severity, _ = _detect_trigger(
        metrics,
        metrics.invocations_in_turn,
        config,
    )
    if metrics.context_tokens >= crit_ctx or live_severity == "CRITICAL":
        status = "CRITICAL"
    elif metrics.context_tokens >= warn_ctx or live_severity == "WARN":
        status = "WARN"
    else:
        status = "OK"

    return {
        "ok": True,
        "conversationId": target_id,
        "hasTranscript": transcript_path is not None,
        "status": status,
        "metrics": metrics_to_dict(metrics),
        "thresholds": {
            "warn_context_tokens": warn_ctx,
            "critical_context_tokens": crit_ctx,
            "low_cache_hit_pct": float(config["low_cache_hit_pct"]),
            "high_invocations_in_turn": int(config["high_invocations_in_turn"]),
            "consecutive_errors_warn": int(config["consecutive_errors_warn"]),
        },
        "alert": {
            "code": live_code,
            "severity": live_severity if live_code else "NONE",
            "step": (
                state.get("last_alert_step")
                if (live_code and state.get("last_alert_code") == live_code)
                else None
            ),
            "liveCode": live_code,
            "liveSeverity": live_severity,
            "lastCode": state.get("last_alert_code"),
            "lastSeverity": state.get("last_alert_severity"),
            "lastStep": state.get("last_alert_step"),
        },
        "recentConversations": recent,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }


def _read_preload_js(app_data_dir: Path) -> bytes:
    preload_path = app_data_dir / "lib" / "node_modules" / "sidecar_sdk" / "preload.js"
    try:
        return preload_path.read_bytes()
    except OSError:
        return b"// Antigravity sidecar preload stub\n"


def _allowed_cors_origin(origin: str | None) -> str | None:
    """Allow local Antigravity sidecar, webview, and localhost origins only."""
    if not isinstance(origin, str):
        return None
    origin = origin.strip()
    if not origin:
        return None
    if origin == "null" or origin.startswith(("sidecar://", "vscode-webview://")):
        return origin
    parsed = urlparse(origin)
    if (
        parsed.scheme in ("http", "https")
        and parsed.hostname in ("127.0.0.1", "localhost")
        and not parsed.username
        and not parsed.password
        and parsed.path in ("", "/")
    ):
        return origin
    return None


def create_server(
    host: str = "127.0.0.1",
    port: int | None = None,
    *,
    app_data_dir: Path | None = None,
    plugin_data_dir: Path | None = None,
    index_html_path: Path | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer for the AGY Meter sidecar."""
    resolved_app = _resolve_app_data_dir(app_data_dir)
    resolved_plugin = _resolve_plugin_data_dir(resolved_app, plugin_data_dir)
    html_path = index_html_path or INDEX_HTML_PATH
    if port is None:
        env_port = os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "").strip()
        try:
            port = int(env_port) if env_port else 8000
        except ValueError:
            port = 8000

    cursor_cache: dict[tuple[str, str], dict[str, Any]] = {}
    cursor_lock = threading.Lock()

    class MeterSidecarHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _write_cors_headers(self) -> None:
            origin = _allowed_cors_origin(self.headers.get("Origin"))
            if origin is not None:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Sidecar-Token")

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self._write_cors_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._write_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path or "/")
            route = parsed.path or "/"
            if route in ("/", "/index.html"):
                try:
                    body = html_path.read_bytes()
                    self._send_bytes(200, "text/html; charset=utf-8", body)
                except OSError as exc:
                    msg = f"<h1>Failed to load index.html: {exc}</h1>".encode("utf-8")
                    self._send_bytes(500, "text/html; charset=utf-8", msg)
                return

            if route == "/preload.js":
                self._send_bytes(
                    200,
                    "application/javascript; charset=utf-8",
                    _read_preload_js(resolved_app),
                )
                return

            if route == "/health":
                self._send_json(200, {"ok": True, "pid": os.getpid()})
                return

            if route == "/api/meter":
                qs = parse_qs(parsed.query)
                conv_param = qs.get("conversationId", [""])[0]
                snap = collect_meter_snapshot(
                    conv_param,
                    app_data_dir=resolved_app,
                    plugin_data_dir=resolved_plugin,
                    cursor_cache=cursor_cache,
                    cursor_lock=cursor_lock,
                )
                status = 200 if snap.get("ok") else 400
                self._send_json(status, snap)
                return

            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")

    return ThreadingHTTPServer((host, port), MeterSidecarHandler)


def main() -> int:
    server = create_server()
    bound_host, bound_port = server.server_address[:2]

    def _shutdown_handler(signum: int, frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown_handler)
            except (OSError, ValueError):
                pass

    print(f"[agy-meter] Listening on http://{bound_host}:{bound_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
