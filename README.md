# agy-harness

Minimalist, zero-dependency (Python 3 stdlib) outer-orchestration harness for **Google Antigravity**.

## Quick Reference (5 Scenarios)

| Scenario | How to use | What happens |
| --- | --- | --- |
| 1. Daily chat | *(Automatic)* | `PreInvocation` stays silent (`{}`) on normal invocations for zero KV-cache noise and injects a compact `[harness]` alert when thresholds trip (optional inline UI meter via `emit_user_markdown: true`). |
| 2. Live telemetry dashboard | Open **AGY Meter** Side Pane | Native Antigravity Sidecar UI (`sidecar://agy-harness/meter/`) polls `/api/meter` every 2s for live context, KV-cache, tool/invocation, and alert telemetry with zero context cost. |
| 3. Noisy exploration / debugging | `/iso <task>` | Runs `workflows/isolate.py` in clean sub-context(s), returns compact JSON only. |
| 4. Context full (`CRITICAL_CTX`) | `/handoff` | Writes `.harness/state.md` and opens a fresh session via `runner/handoff.py`. |
| 5. Multi-phase long task | `/relay <goal>` | Generates `.harness/plan.json`, previews `--dry-run`, and runs `phase_runner.py`. |

## Architecture (Hybrid A + B)

1. **Zero-Noise Telemetry & Context Guard (`plugins/agy-harness/`)**
   - `hooks.json` registers a `PreInvocation` hook (`hooks/pre_invocation.py`, emitting ASCII-safe UTF-8 JSON for Windows `cp950` compatibility).
   - Incrementally tails Antigravity's `transcript.jsonl` via an offset + prefix/tail-hash cursor (`parse_transcript_incremental`) with atomic state writes for real `input_tokens`, `cache_read_tokens`, turn/invocation counts, consecutive errors, and elapsed time.
   - **KV-Cache protection**: Under normal operation (`emit_user_markdown: false`, default), `PreInvocation` returns `{}`—zero wasted context tokens and zero prefix-cache disruption. When thresholds trip, it emits a plain `systemMessage` without `metadata` so Antigravity builds without `metadata.user_markdown` support reliably deliver alerts. Opt in with `emit_user_markdown: true` to render the inline UI meter (`metadata.user_markdown`) on supported builds.
   - Emits a single-line compact alert to the model only when thresholds trip (with cooldown, severity-escalation, model-switch, and input-dilution guards).

2. **Ultra-Thin Slash Skills (`plugins/agy-harness/skills/`)**
   - `/iso`: wraps `workflows/isolate.py` (`run_workflow`), forwarding prior step JSON output automatically (or via `{prev}`) in `pipeline` mode.
   - `/handoff`: wraps `.harness/state.md` + `runner/handoff.py`.
   - `/relay`: wraps `.harness/plan.json` + `runner/phase_runner.py`.

3. **Cross-Session Phase Runner (`runner/phase_runner.py`)**
   - External Python orchestrator driving Antigravity's `ConversationService` (`CreateConversation` / `GetConversation` / `UpdateConversation`).
   - Runs multi-phase workflows in **fresh conversations** (true context reset) linked by a UTF-8 safe head+tail bounded `state.md` handoff, handoff-update verification on `RUN_STATE_IDLE`, `timed-out` tagging on timeout, and local deterministic `verify_cmd` checks with process-tree timeout termination (`verify_timeout_sec`).

4. **AGY Meter Sidecar UI Panel (`plugins/agy-harness/sidecars/meter/`)**
   - `sidecar.json` registers a native Antigravity Auxiliary Pane (`SIDECAR_UI_ENTRYPOINT_AUX_PANE`) running `python server.py` with `restart_policy: "always"`.
   - `server.py` runs a zero-dependency `ThreadingHTTPServer` exposing `/`, `/preload.js`, `/health`, and `/api/meter`, reusing `hooks/meter_core.py` incremental transcript parsing, model-aware thresholds, and trigger detection.
   - `index.html` provides a self-contained light/dark dashboard (polling `/api/meter` every 2s, 10s when hidden) with conversation selector (`Auto` or recent conversations), context progress bar with warning tick, KV-cache hit rates, invocation/turn/tool/elapsed metrics, token breakdown, and active alert banner—with zero impact on model context or KV cache.

## Installation & Sync

Antigravity's global plugin scanner skips Windows directory junctions, so install or sync the plugin into `~/.gemini/config/plugins/agy-harness` via:

```powershell
git clone https://github.com/XDkab1g0n/agy-harness.git
cd agy-harness
python scripts/install_plugin.py
```

`install_plugin.py` also bundles `runner/{handoff.py,phase_runner.py}` into the installed plugin directory and resolves skill paths to the installed plugin location automatically.

To remove the global copy:
```powershell
python scripts/install_plugin.py --uninstall
```

## Configuration

Copy `config.example.json` to `config.json` (repo root) or `$PLUGIN_DATA/config.json` to override thresholds:

- `warn_context_tokens` (default `80000`)
- `critical_context_tokens` (default `140000`)
- `low_cache_hit_pct` (default `50.0`, evaluated once `invocations >= 3` and `context_tokens >= 20000`)
- `high_invocations_in_turn` (default `12`)
- `consecutive_errors_warn` (default `2`)
- `cooldown_invocations` (default `4`)
- `ui_every_n` (default `3`)
- `emit_user_markdown` (default `false`; set `true` only on Antigravity builds that support `systemMessage.metadata.user_markdown`)
- `model_thresholds` (built-in defaults: `gemini` `120k/200k`, `claude` `80k/140k`, `gpt-4o` `70k/110k`; override via `config.json`)

## Cross-Session Runner Usage

Preview prompts and validate a plan without hitting the server (use `--work-dir` if running outside project root):
```powershell
python runner/phase_runner.py --plan runner/example_plan.json --dry-run
```

Run live against Antigravity's local Language Server (uses `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`):
```powershell
python runner/phase_runner.py --plan runner/example_plan.json --work-dir .
```

Optional per-phase fields: `verify_timeout_sec` (default `120.0`), `verify_shell` (`"default"`, `"powershell"`, `"cmd"`, or `"sh"`), `require_state_update` (defaults to `true` when `verify_cmd` is omitted, `false` otherwise).

## AGY Meter Sidecar Usage

Once synced via `python scripts/install_plugin.py`, Antigravity's Language Server discovers `sidecars/meter/sidecar.json` and launches **AGY Meter** automatically in the Side Pane (`sidecar://agy-harness/meter/`).

For standalone local testing outside Antigravity:
```powershell
python plugins/agy-harness/sidecars/meter/server.py
```
- Binds `127.0.0.1:$ANTIGRAVITY_SIDECAR_WEB_PORT` (default `8000`).
- Routes: `/` (`index.html`), `/preload.js`, `/health`, and `/api/meter` (optional `?conversationId=<id>`, otherwise uses `ANTIGRAVITY_CONVERSATION_ID` or the newest local conversation).

## Testing

```powershell
python -m unittest discover -s tests -v
```
