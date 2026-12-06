"""Reusable sub-context isolation workflow for Antigravity run_workflow."""

import json

DEFAULT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": {"type": "string"}},
        "files": {"type": "array", "items": {"type": "string"}},
        "next_actions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "findings", "files"],
}

cfg = args if isinstance(args, dict) else {}
tasks = cfg.get("tasks") or []
if not isinstance(tasks, list) or not tasks:
    raise ValueError("args.tasks must be a non-empty list of task objects")

mode = cfg.get("mode", "parallel")
if mode not in ("parallel", "pipeline"):
    raise ValueError(f"Invalid mode: {mode!r}. Expected 'parallel' or 'pipeline'.")

schema = cfg.get("schema") or DEFAULT_SCHEMA


def _make_agent(item: dict):
    role = str(item.get("role") or "Sub-Context Worker")
    prompt = str(item.get("prompt") or "").strip()
    if not prompt:
        raise ValueError(f"Task {role!r} is missing a prompt")
    model = item.get("model") or "flash"
    workspace = item.get("workspace") or "inherit"
    wrapped_prompt = (
        f"{prompt}\n\n"
        "Stay concise. Return only high-density verified findings via finish."
    )
    return agent(
        prompt=wrapped_prompt,
        schema=schema,
        role=role,
        type_name="self",
        workspace=workspace,
        model=model,
    )


phase(f"isolate ({mode}, {len(tasks)} task(s))")
if mode == "pipeline":
    results = await pipeline(tasks, _make_agent)
else:
    results = await parallel(tasks, _make_agent)

print(json.dumps(results, ensure_ascii=False, indent=2))
