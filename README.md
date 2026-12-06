# agy-harness

Minimalist, zero-dependency (Python 3 stdlib) outer-orchestration harness for **Google Antigravity**.

## Quick Reference (4 Scenarios)

| Scenario | How to use | What happens |
| --- | --- | --- |
| 1. Daily chat | *(Automatic)* | `PreInvocation` meter shows ctx/cache in UI; silent to model unless thresholds trip. |
| 2. Noisy exploration / debugging | `/iso <task>` | Runs `workflows/isolate.py` in clean sub-context(s), returns compact JSON only. |
| 3. Context full (`CRITICAL_CTX`) | `/handoff` | Writes `.harness/state.md` and opens a fresh session via `runner/handoff.py`. |
| 4. Multi-phase long task | `/relay <goal>` | Generates `.harness/plan.json`, previews `--dry-run`, and runs `phase_runner.py`. |

## Architecture (Hybrid A + B)

1. **Zero-Noise Telemetry & Context Guard (`plugins/agy-harness/`)**
   - `hooks.json` registers a `PreInvocation` hook (`hooks/pre_invocation.py`).
   - Parses Antigravity's `transcript.jsonl` for real `input_tokens`, `cache_read_tokens`, turn/invocation counts, consecutive errors, and elapsed time.
   - **KV-Cache protection**: Under normal operation, renders a crisp 1-line meter only to the UI (`metadata.user_markdown`) while sending `systemMessage: ""` to the model—zero wasted context tokens and zero prefix-cache disruption.
   - Emits a single-line compact alert to the model only when thresholds trip (with cooldown & severity-escalation protection).

2. **Ultra-Thin Slash Skills (`plugins/agy-harness/skills/`)**
   - `/iso`: wraps `workflows/isolate.py` (`run_workflow`).
   - `/handoff`: wraps `.harness/state.md` + `runner/handoff.py`.
   - `/relay`: wraps `.harness/plan.json` + `runner/phase_runner.py`.

3. **Cross-Session Phase Runner (`runner/phase_runner.py`)**
   - External Python orchestrator driving Antigravity's `ConversationService` (`CreateConversation` / `GetConversation`).
   - Runs multi-phase workflows in **fresh conversations** (true context reset) linked by a bounded `state.md` handoff and local deterministic `verify_cmd` checks (0 LLM tokens for pass/fail gating).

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

## Cross-Session Runner Usage

Preview prompts and validate a plan without hitting the server:
```powershell
python runner/phase_runner.py --plan runner/example_plan.json --dry-run
```

Run live against Antigravity's local Language Server (uses `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`):
```powershell
python runner/phase_runner.py --plan runner/example_plan.json
```

## Testing

```powershell
python -m unittest discover -s tests -v
```
