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
    task_schema = item.get("schema") or schema
    wrapped_prompt = (
        f"{prompt}\n\n"
        "Stay concise. Return only high-density verified findings via finish."
    )
    return agent(
        prompt=wrapped_prompt,
        schema=task_schema,
        role=role,
        type_name="self",
        workspace=workspace,
        model=model,
    )


phase(f"isolate ({mode}, {len(tasks)} task(s))")
if mode == "pipeline":
    results = []
    prev_result = None
    prev_role = ""
    for idx, item in enumerate(tasks, start=1):
        role = str(item.get("role") or f"Step {idx}")
        base_prompt = str(item.get("prompt") or "").strip()
        if not base_prompt:
            raise ValueError(f"Task {role!r} is missing a prompt")
        item_with_ctx = dict(item)
        if idx > 1:
            prev_json = json.dumps(prev_result, ensure_ascii=False)
            if "{prev}" in base_prompt:
                item_with_ctx["prompt"] = base_prompt.replace("{prev}", prev_json)
            else:
                item_with_ctx["prompt"] = (
                    f"{base_prompt}\n\n"
                    f"## Previous Step Result (step {idx - 1}: {prev_role})\n"
                    f"```json\n{prev_json}\n```"
                )
        res = await _make_agent(item_with_ctx)
        results.append(res)
        prev_role = role
        prev_result = res
else:
    results = await parallel(tasks, _make_agent)

print(json.dumps(results, ensure_ascii=False, indent=2))
