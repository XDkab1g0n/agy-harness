---
name: iso
description: Isolate noisy exploration, debugging, or multi-angle checks in clean sub-contexts via run_workflow, returning compact JSON only.
---

# `/iso` — Sub-Context Isolation

Offload noisy work via `run_workflow`:

- `ScriptPath`: `~/.gemini/config/plugins/agy-harness/workflows/isolate.py`
- `Args`:
  ```json
  {
    "mode": "parallel",
    "tasks": [
      {
        "role": "Worker role",
        "prompt": "Exact scope and verified facts required.",
        "model": "flash",
        "workspace": "inherit"
      }
    ]
  }
  ```
- Split independent angles into multiple `tasks` (`mode: "parallel"`); use `"pipeline"` when later steps depend on earlier ones—each step's JSON result is passed into the next task's prompt (appended automatically, or substituted at `{prev}`).
