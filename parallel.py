"""``delegate_parallel``: two subtasks in one delegation call.

The measured problem: asked to "split into two and run them in parallel", the local
model either reaches for a task-board tool or calls ``delegate_task`` twice with one
task each — sequential, not parallel — and no amount of prose moved it (3 arms).
A tool whose *schema* has two required goals cannot be split that way, so the
constraint lives in the argument shape instead of in an instruction.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Optional

SCHEMA = {
    "name": "delegate_parallel",
    "description": (
        "Run exactly two subtasks in parallel: one call, two subagents, results returned together. "
        "Use this whenever the user asks to split work into two parts and run them in parallel "
        '("2つに分けて並列で走らせて"). Prefer it over calling `delegate_task` twice, which runs '
        "the subtasks in sequence instead of in parallel."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "goal_a": {
                "type": "string",
                "description": "First subtask. Self-contained: the child sees only this.",
            },
                "goal_b": {
                    "type": "string",
                    "description": "Second subtask. Self-contained, and independent of goal_a's output.",
                },
                "context": {
                    "type": "string",
                    "description": "Background both children need (paths, constraints). Repeated in each task.",
                },
            },
            "required": ["goal_a", "goal_b"],
    },
}


def build_tasks(goal_a: str, goal_b: str, context: str = "") -> list[dict[str, Any]]:
    """One delegation batch with exactly two entries — the whole point of this tool."""
    shared = (context or "").strip()
    tasks: list[dict[str, Any]] = [{"goal": goal_a.strip()}, {"goal": goal_b.strip()}]
    if shared:
        for task in tasks:
            task["context"] = shared
    return tasks


def run(
    args: Optional[dict[str, Any]],
    *,
    parent_agent: Any = None,
    delegate: Optional[Callable[..., Any]] = None,
) -> Any:
    """Validate, build the batch, hand it to the real delegation path.

    ``delegate`` is injectable so tests never spawn a subagent.
    """
    args = dict(args or {})
    goal_a = str(args.get("goal_a") or "").strip()
    goal_b = str(args.get("goal_b") or "").strip()
    if not goal_a or not goal_b:
        return {"error": "delegate_parallel needs both goal_a and goal_b; for a single task use delegate_task."}
    if parent_agent is None:
        return {"error": "delegate_parallel needs an agent context; call delegate_task directly instead."}
    tasks = build_tasks(goal_a, goal_b, str(args.get("context") or ""))
    if delegate is None:
        from tools.delegate_tool import delegate_task as delegate  # local import: only in a live agent
    try:
        return delegate(tasks=tasks, parent_agent=parent_agent)
    except Exception as error:  # noqa: BLE001 - surfaced to the model as a tool error
        return {"error": f"delegate_parallel failed: {type(error).__name__}: {error}"}


def run_text(args: Optional[dict[str, Any]], *, parent_agent: Any = None,
             delegate: Optional[Callable[..., Any]] = None) -> str:
    """``run()`` adapted to the tool-result contract: a handler must return ``str``.

    Core's ``_normalize_handler_result`` accepts a string or the multimodal envelope
    and turns anything else into
    ``{"error": "Tool handler returned unsupported result type: dict"}`` — which is
    what the model saw on both machines until 2026-11-30. The dict stays the testable
    return value; the JSON string is only the boundary.
    """
    result = run(args, parent_agent=parent_agent, delegate=delegate)
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(result)
