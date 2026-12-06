---
name: relay
description: Turn a multi-step goal into a cross-session phase plan with fresh context per phase and local deterministic verification.
---

# `/relay` — Cross-Session Phase Relay

1. Draft `.harness/plan.json` (2–3 phases; use `flash` for exploration and `pro` for implementation + a local deterministic `verify_cmd` where possible):
   - Schema: `{"state_file": ".harness/state.md", "phases": [{"name": "...", "model": "flash|pro", "prompt": "...", "verify_cmd": "..."}]}`.
2. Preview without starting sessions:
   ```powershell
   python ~/.gemini/config/plugins/agy-harness/runner/phase_runner.py --plan .harness/plan.json --dry-run
   ```
   Show the user a compact phase summary table and ask to proceed (skip asking if the user explicitly said `run` / `直接跑`).
3. Execute live:
   ```powershell
   python ~/.gemini/config/plugins/agy-harness/runner/phase_runner.py --plan .harness/plan.json
   ```
   (Rerun outside sandbox if localhost Language Server is blocked.) Report per-phase status and conversation IDs.
