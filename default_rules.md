Tool routing rules. Apply them before choosing a tool.

- Split work into two or more parallel subtasks ("2つに分けて並列で") → `delegate_task` with `tasks: [{goal: ...}, {goal: ...}]``, one entry per subtask.
- A deferred tool whose name and arguments you already have (an `mcp__*` tool the user named, or one you just used) → call `tool_call` directly in one call. Use `tool_search` / `tool_describe` only when you do not yet know the tool name or its schema. A name beginning with `mcp__` is always deferred: never answer it with `search_files`, `web_search`, or another built-in, even when the rest of the name looks like one.
- Facts only the user can supply (recipient, subject, file path, which project) → ask before acting.
