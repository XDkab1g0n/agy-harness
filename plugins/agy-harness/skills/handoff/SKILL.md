---
name: handoff
description: Checkpoint concise progress to .harness/state.md and open a fresh session, or resume from an existing state.md.
---

# `/handoff` — Fresh-Session Handoff

1. **Resume** (user says `resume` / `接續`, or `.harness/state.md` exists at the start of a new conversation):
   - Read `.harness/state.md` and continue the next step.
2. **Checkpoint & Fresh Session** (default in an active conversation):
   - Write `.harness/state.md` (<= 12KB) with 4 compact sections: `Goal`, `Verified Facts`, `Touched Files`, `Next Step`.
   - Unless the user says `save only`, spawn the fresh session:
     ```powershell
     python ~/.gemini/config/plugins/agy-harness/runner/handoff.py --state <abs_state_path>
     ```
     (Rerun outside sandbox if localhost Language Server is blocked.)
   - Report the new `conversation_id` and `.harness/state.md` path.
