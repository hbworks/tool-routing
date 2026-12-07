Tool routing rules. Apply them before choosing a tool.

- Split work into two or more parallel subtasks ("2つに分けて並列で") → `delegate_task` with `tasks: [{goal: ...}, {goal: ...}]`, one entry per subtask.
- A deferred tool (an `mcp__*` name the user gave, or one that only `tool_search` lists) whose name and arguments you already have → when `tool_call` is among this session's tools, call `tool_call` directly in one call; use `tool_search` / `tool_describe` only when you do not yet know the name or its schema. Never answer such a tool with `search_files`, `web_search`, or another built-in, even when the rest of the name looks like one. If `tool_call` is not among this session's tools, deferral is off and that tool is an ordinary one: call it by its own name.
- Facts only the user can supply (recipient, subject, file path, which project) → ask before acting.
