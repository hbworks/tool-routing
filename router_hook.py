"""Ask a local decision model which action class a request belongs to, per turn.

Why this exists: the system-prompt section cannot teach A3. Eight arms on
2026-11-28 showed a bare "split it in two" request landing on ``kanban_*``,
``read_file``+``terminal``, or the agent doing the work itself, and the plugin's
own note says adding a section erases the earlier ones. What the model *can* do is
the classification itself — measured 2026-11-29 over 20 Japanese requests:

  d1-3B-Q8 (llama-server)      19/20, delegate_parallel 5/5, no false positive on
                               the other 15, chosen-label probability 0.84 on A3's
                               own wording
  Qwen3.6-35B (forced choice)  18/20, but no probabilities and one wild misfire
  d1-2B-Q8                     16/20, and confidently wrong (0.75-0.84 on misses)

So the missing piece is a nudge at the moment the request arrives, not more prose
in the system prompt.

``pre_llm_call`` is that moment: the returned ``{"context": ...}`` is appended to
the user message (never the cached system prefix), it fires once per user message,
and it fails open — a slow or absent router costs latency, never the turn
(``plugins.hook_callback_timeout`` is 30 s, and only ``pre_tool_call`` fails
closed). Nothing here blocks a tool.

Settings live in ``plugins.entries.tool-routing.settings``:

  ``router_enabled``   bool   off by default; the section still works without it
  ``router_url``       str    default http://127.0.0.1:8080/v1/systemone
  ``router_threshold`` float  gate on ``probabilities[choice]`` (default 0.65)
  ``router_timeout_s`` float  per-request ceiling (default 2.0)
  ``router_model``     str    model id for servers that serve several models on one
                              endpoint (LM Studio and Splash both need it)
  ``router_api_key_env`` str  name of the environment variable holding a bearer token
                              (LM Studio 401s without one). Read at call time, never
                              stored in config: the profile's own .env supplies it.

Only the ``delegate_parallel`` class injects anything: it is the one class whose
measured precision is 1.00 at that threshold, and the one the agent gets wrong.
"""

from __future__ import annotations

import json
import math
import re
import http.client
import logging
import os
from pathlib import Path
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:8080/v1/systemone"
#: v3-criteria calibration (2026-12-06): the hard negatives stay at or below .36
#: (H8 .352 in the session condition; .247 in the recorded table), while R03/R05
#: are .690/.862. 0.65 keeps a margin and still injects every true split except the
#: follow-up F5 (.584).
DEFAULT_THRESHOLD = 0.65
DEFAULT_TIMEOUT_S = 2.0

#: Ceiling for router_timeout_s. The hook runs inline and core abandons a hook callback
#: after plugins.hook_callback_timeout (30 s by default), so a longer HTTP timeout would
#: never be observed as the plugin's own abstention.
MAX_TIMEOUT_S = 30.0

QUESTION = "action"

#: The four classes. Wording is the calibration lever, not the threshold: on d1-3b the
#: probabilities are deterministic (same text, same number, spread 0.000 over 5 repeats),
#: so a 28-prompt fixture set plus 7 held-out prompts decides it. This wording moved the
#: traps down (H5 0.680→0.183 "並列でリクエストを投げるコード", H8 0.630→0.247 "順番に流して")
#: and the three-way split up (R05 0.551→0.862), which leaves the 0.65 gate with a 0.44
#: margin instead of 0.20 (measured 2026-12-06).
INSTRUCTIONS = "この依頼に対して、エージェントは最初にどの種類の行動を取るべきか。"

CRITERIA = {
    "delegate_parallel": (
        "依頼の中で、別々のエージェントに同時に任せられる独立した作業が2つ以上ある"
        "（最後に1つにまとめる作業が付いていても該当）。作業の対象は依頼文から特定できる。"),
    "single_tool": (
        "ツールを1回呼べば足りる。名前・引数・対象が依頼文から決まる。"
        "順番に流す1本の手順（ビルドしてからテスト）もここ。"),
    "ask_user": "宛先・対象・対象物・数量など、ユーザーしか持たない事実が足りない。先に聞く。",
    "do_directly": (
        "ツールを使わず、その場の知識で答える。説明・定義・比較・コード例の提示。"
        "「並列」が題材として出てくるだけならここ。"),
}

#: English imperative, one paragraph, naming the tools to call and not to call.
#: Measured elsewhere in this plugin: a block/instruction in English moves the model,
#: the same words in Japanese prose do not.
HINT = (
    "Routing check: this request splits into independent subtasks "
    "(router: delegate_parallel, p={prob:.2f}).\n"
    "Call `delegate_task` **once, before any other tool**, with one `tasks` entry per subtask the "
    "request names — two entries for a two-way split, three for a three-way. The final summary is "
    "your job: do not add an entry for it. Do not pad the array with a filler entry, and never add "
    "a task whose goal says it has no work. Do not read the repository first: put that reconnaissance "
    "inside each goal (e.g., \"まずリポジトリのテスト構成を確認し、その上で…\").\n"
    "Do not call terminal, read_file or execute_code yourself, and do not do the subtasks yourself. "
    "If the call comes back rejected, correct its shape and call it again — that retry is expected."
)

#: Returned by the pre_tool_call guard when the model collapses the split into one task.
SPLIT_BLOCK = (
    "this request names several independent subtasks, and `tasks` must be a JSON array "
    "holding one object per subtask — at least two, and no filler entry to pad the array (a "
    "string-encoded array does not count). Call `delegate_task` again with one entry per subtask the "
    "request names — two entries for a two-way split, three for a three-way — in this shape:"
    '\n"tasks": [{"goal": "<subtask 1>", "context": "<paths>"}, '
    '{"goal": "<subtask 2>", "context": "<paths>"}, …one entry per subtask]\n'
    "Collapsing the split into one task, or padding it with a placeholder, is not allowed — and you "
    "must not do the work yourself. "
    # Measured 2026-12-07: after a 1-task block the model over-corrected to 3 entries for a
    # request that names two, so the count is pinned to what the request names. This text
    # is only reached when the guard could not pin that count (no parseable total, or a
    # call at or below it), so here it stays an instruction, not an enforcement claim.
    "Use ONLY the subtasks the request names: a request that names two items gets exactly two "
    "entries. Do not add a third entry it did not ask for (a summary, a report, a check)."
)


def split_block_message(tasks: Any, named: Optional[int] = None) -> str:
    """``SPLIT_BLOCK`` prefixed with the shape the model actually sent.

    When ``named`` is known (the request said "2つ"/"3本"/"two"), an over-split gets a
    count-specific message instead: the model added an entry the request did not name,
    usually for the final summary. The measured 2026-12-07 note still applies to the
    shape path: three identical 1-task calls survived a shape-agnostic message, so
    naming the observed shape ("you sent 1 task") is what moved the model.
    """
    if isinstance(tasks, list) and named is not None and len(tasks) > named:
        return ("Rejected: you sent %d tasks but the request names %d work item%s — the final "
                "summary is your job, so do not add an entry for it. Call `delegate_task` again "
                "with exactly %d entries, one per work item the request names, in this shape:"
                '\n"tasks": [{"goal": "<work item 1>", "context": "<paths>"}, …one per work item]\n'
                % (len(tasks), named, "" if named == 1 else "s", named))
    if isinstance(tasks, list):
        usable = sum(1 for t in tasks
                     if isinstance(t, Mapping) and str(t.get("goal") or "").strip())
        seen = "you sent %d task%s" % (len(tasks), "" if len(tasks) == 1 else "s")
        if usable != len(tasks):
            seen += " (%d without a usable `goal`)" % (len(tasks) - usable)
    elif tasks is None:
        seen = "you sent no `tasks` array"
    else:
        seen = "you sent `tasks` as %s" % type(tasks).__name__
    return "Rejected: %s — %s" % (seen, SPLIT_BLOCK)


#: Goals that pad the array without doing work. A literal placeholder is the tell
#: (measured 2026-12-06 twice: a third entry whose goal was "dummy", and one that was
#: "unused"). The list stays a denylist on purpose — a length test would reject terse
#: real goals, and a slipped placeholder only costs one idle child, not a wrong split.
FILLER_GOALS = frozenset({
    "", "-", "...", "…", "dummy", "unused", "spare", "extra", "noop", "no-op", "skip",
    "null", "nil", "tbd", "n/a", "na", "none", "placeholder", "filler",
    "ダミー", "未使用", "不要", "なし",
})

#: The tool's own refusal patterns (``tools/delegate_tool_tasks.py``, #81141). A plugin
#: may not import core, so they are mirrored here; keep them in step if that file moves.
_PLACEHOLDER_GOAL_RE = re.compile(r"^(todo|task\s*\d+)$", re.IGNORECASE)
_TEMPLATE_MARKER_RE = re.compile(
    r"<[A-Za-z][A-Za-z0-9]*(?:[ _-][A-Za-z0-9]+)+>|\{[A-Za-z][A-Za-z0-9]*(?:[ _-][A-Za-z0-9]+)+\}")

#: Work-item counts a request can name. The pre_tool_call guard uses the first explicit
#: count to reject an over-split ("2つ" + a third entry for the summary). Open-ended
#: counts ("2件以上") and per-item suffixes ("1本ずつ", "2 tasks each") are not totals and
#: are skipped. Four shapes count: a digit + Japanese counter, a kanji numeral + counter,
#: a digit + English work-item noun ("2 tasks", "3 files"), and a spelled English numeral
#: ("two"). The English digit form was missing until 2026-12-08: ``named_count("Split into
#: 2 tasks")`` returned ``None``, so the over-split check could not fire on it.
_JP_COUNT = {"二": 2, "三": 3, "四": 4, "五": 5, "六": 6}
_EN_COUNT = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
_COUNT_RE = re.compile(r"(\d+)\s*(?:つ|件|本|個|項目)(以上|以下|程度|くらい|ずつ)?")
_JP_COUNT_RE = re.compile(r"([二三四五六])\s*(?:つ|件|本|個|項目)(以上|以下|程度|くらい|ずつ)?")
#: The noun list is what keeps a stray number from reading as a work-item total: only a
#: digit followed by one of these words is a count. "each"/"apiece" marks a per-item rate
#: ("2 tasks each"), not a total, so it lands in group 2 and is skipped like "ずつ".
_EN_UNIT = (r"(?:sub-?tasks?|tasks?|work\s+items?|items?|files?|articles?|posts?|"
            r"sections?|parts?|pieces?|entries?|deliverables?)")
_EN_DIGIT_COUNT_RE = re.compile(r"\b(\d+)\s*" + _EN_UNIT + r"\b(?:(\s+each\b|\s+apiece\b))?",
                                re.IGNORECASE)
_EN_COUNT_RE = re.compile(r"\b(two|three|four|five|six)\b", re.IGNORECASE)


def named_count(message: Any) -> Optional[int]:
    """The work-item count a request names, or ``None``.

    The first explicit count wins ("3本の記事を1本ずつ" is 3, not 1). Open-ended
    counts ("2件以上") and per-item suffixes ("1本ずつ", "2 tasks each") are not totals,
    so they are skipped. A digit + Japanese counter, a kanji numeral + counter, a digit
    + English work-item noun ("2 tasks", "3 files") and a spelled-out English numeral
    ("two") are all covered; a message with no count returns ``None``, which means the
    guard cannot check the arity and stays out of the way.
    """
    if not isinstance(message, str):
        return None
    for pattern, mapping in ((_COUNT_RE, None), (_JP_COUNT_RE, _JP_COUNT),
                             (_EN_DIGIT_COUNT_RE, None)):
        for match in pattern.finditer(message):
            if match.group(2):
                continue
            token = match.group(1)
            count = int(token) if mapping is None else mapping[token]
            if 2 <= count <= 6:
                return count
    match = _EN_COUNT_RE.search(message)
    if match:
        return _EN_COUNT[match.group(1).lower()]
    return None


def _has_filler(tasks: list) -> bool:
    """True when a task cannot do work: no mapping, no goal, or a placeholder goal.

    Mirrors the tool's refusal patterns (``tools/delegate_tool_tasks.py``, #81141) so a
    blocked call comes back with the shape guidance instead of a bare tool error, and is
    deliberately stricter about trailing punctuation: ``task 1。`` / ``TODO。`` are
    placeholders even though the tool's own bare ``todo`` / ``task N`` pattern misses
    the punctuation. Other patterns are a bare ``task 2``, an unexpanded
    ``<feature_name>`` template marker, and tokens seen in practice ("dummy",
    "unused"). The length rule is the tool's business, not the guard's — a terse goal
    has a better error of its own.
    """
    for task in tasks:
        goal = task.get("goal") if isinstance(task, Mapping) else None
        if not isinstance(goal, str) or not goal.strip():
            return True
        flat = " ".join(goal.lower().split())
        # Both the denylist and the tool's own patterns get the same trailing-punctuation
        # strip: "task 1。" (a Japanese sentence end) is a placeholder in practice even
        # though the tool's own ^(todo|task\s*\d+)$ misses it. The guard may be stricter
        # than the tool here; the tool error is still a valid filter behind this one.
        stripped = flat.rstrip(".:。、")
        if stripped in FILLER_GOALS or _PLACEHOLDER_GOAL_RE.match(stripped):
            return True
        if _TEMPLATE_MARKER_RE.search(goal):
            return True
    return False

#: Returned when the router already flagged this turn as a split (2+ independent items)
#: and the model answered by asking the user which task to run instead.
#:
#: Measured 2026-12-07 on the agent2 battery: Qwen4-35B-A3B IQ2_M answers the A3 request
#: ("2つの子エージェントに分けて並列で走らせて") with `clarify` 0/5, while the same model
#: builds a correct two-task `delegate_task` when the tool is named (A3b 5/5). The trigger
#: is the router's own per-turn verdict, so the ask_user class is never touched and no
#: model identity is involved.
ASK_BLOCK = (
    "Stop asking and delegate: this request already names independent work items. "
    "Call `delegate_task` once with `tasks` holding one entry per item the request names, "
    "each `goal` self-contained (the child cannot see this conversation). Do not call "
    "`clarify` to ask which task to run — split it yourself, then report every result."
)

#: One refusal is enough: a model that insists still gets its question through.
ASK_BLOCK_LIMIT = 1

#: How often one turn may be blocked before the call is let through, so a model that
#: keeps the wrong shape still finishes instead of looping.
#:
#: Raised 3 → 5 (2026-12-07). Measured on IQ2_M in a real session: three identical
#: one-task `delegate_task` calls, then the limit expired and the call went through with a
#: single task — the model never converged inside three attempts. Five costs two more
#: turns on a model that cannot fix the shape; that is cheaper than a session that ends in
#: the collapsed split this guard exists to prevent.
SPLIT_BLOCK_LIMIT = 5

#: Cap for the per-session/per-turn state tables. Eviction removes the oldest single
#: entry; a full clear would drop an in-flight guard when a new session arrives
#: (measured 2026-12-08: session 65 cleared _forced, so session 1's one-task
#: delegate_task passed instead of being blocked).
#:
#: Residual risk, accepted: past the cap the oldest entry still goes, so a guard is lost
#: if ``STATE_LIMIT`` other sessions inject between this turn's hint and its first
#: ``delegate_task`` — a window of one turn. Nothing in the state says whether a turn is
#: still in flight, so no eviction order can protect an unfinished guard; the cap only
#: bounds growth. 512 sessions are far beyond one desktop profile, and losing a guard
#: costs a collapsed split in one turn, not a wrong split forever.
STATE_LIMIT = 512

#: A message that already names the tool needs no nudge.
_SKIP_MARKERS = ("delegate_task", "delegate_parallel")

#: The platform value core stamps on a delegate child (``agent/subagents/spawn.py:319``).
#: Preferred over ``parent_session_id``, which is ALSO set when a main session is resumed
#: or branched (``hermes_cli/cli_commands_mixin.py:698,782``): keying on it would silently
#: stop routing every resumed conversation.
_CHILD_PLATFORM = "subagent"

#: Line-start markers of a user-role row that is not a user's request: a generated
#: notification, or a context block another component prepended. Measured on the live
#: profile 2026-12-08 over 1,385 user rows — CONTEXT: 254, [Discussion: 53, [kanban] 31,
#: # Kanban task 18, [ASYNC DELEGATION 11, [Group chat: 2 = 369 rows (27%), and 37 of the
#: 45 distinct split-shaped messages in 100 days. Each one cost a router call, and the
#: kanban titles sat at p=.52-.63 — one step below the gate that injects.
_MACHINE_PREFIXES = (
    "[kanban]", "# kanban task", "## kanban task", "### kanban task",
    "[discussion:", "[async delegation", "[group chat:", "context:",
)


def machine_prefix(message: Any) -> str:
    """The generated-notification marker ``message`` starts with, or ``""``.

    Only a line-start marker counts: a request that merely mentions kanban, CONTEXT or
    Discussion is still the user's own words and must be classified (measured: the
    router's domain is the user's request, and the markers above are produced by the
    gateway, a peer agent, or the kanban board).
    """
    if not isinstance(message, str):
        return ""
    head = message.lstrip().lower()
    for prefix in _MACHINE_PREFIXES:
        if head.startswith(prefix):
            return prefix
    return ""


def is_machine_message(message: Any) -> bool:
    """True when the row is a generated notification/context block, not a request."""
    return bool(machine_prefix(message))


def _core_max_spawn_depth() -> Any:
    """``delegation.max_spawn_depth`` — core's cap on how deep a spawn tree may go.

    Core's authority is ``agent/subagents/config.py:_get_max_spawn_depth``, which
    defaults to ``MAX_DEPTH = 1`` (flat: parent at depth 0 -> child at depth 1, the child
    is a leaf) and floors anything lower at 1. That module is a *private* core import
    (``hermes plugins validate`` flags it, catalog rule 9), so the same key is read from
    the config layer instead, which is a documented plugin surface and is cached on the
    file signature. Keep the default and the floor in step with core if it changes.

    Imported at call time: a host without the config layer must degrade to the previous
    behaviour (route everything), never to a silent skip.
    """
    from hermes_cli.config import load_config_readonly
    delegation = (load_config_readonly() or {}).get("delegation") or {}
    try:
        depth = int(delegation.get("max_spawn_depth", 1))
    except (TypeError, ValueError):
        return 1
    return max(1, depth)

#: Current messages longer than this are classified alone even when a previous
#: exchange exists. Measured 2026-11-29 (38 rows, one run each): prepending the
#: previous exchange to *every* turn moved a self-contained four-class request
#: (R08, 35 chars: "前に話した僕の好きな食べ物、覚えてる？") from ``ask_user`` p=0.46
#: to ``ask_user`` p=0.89, i.e. it did not change the label but rewrote the
#: confidence, and one main-bench row lost its delegate hit in an earlier Q8 run.
#: Short elliptical follow-ups are what the context is for: the five measured ones
#: (7-18 chars) went from 0/5 to 4-5/5 over the 0.7 gate with context (n=10), 0/5 to 0/5
#: hard-negative false positives. ``0`` restores "always prepend".
CONTEXT_TRIGGER_CHARS = 30

#: Characters kept from each half of the previous exchange. Measured on 10 elliptical
#: follow-ups: with the message alone, all five true splits were labelled right but landed
#: at p=0.41-0.63, so the 0.7 gate injected nothing (0/5). Adding the immediately previous
#: exchange put them over the gate — 4/5 in the first run (2026-11-29) and 5/5 in both
#: confirmations (2026-11-30: Q8 on llama-server, Q4 on LM Studio, same fixture) — with
#: 0/5 hard-negative false positives and +5 ms. Two extra unrelated exchanges dropped it
#: back to 3/5 — hence the last exchange only, and a hard cap. n=10, so quote it as 4-5/5.
CONTEXT_CHARS = 240

CONTEXT_HEADER = "直前に交わしたやりとり:\n"
CONTEXT_ASK = "\n\n今回の依頼: "
_ROLE_LABELS = {"user": "ユーザー", "assistant": "アシスタント"}


def _text_of(message: Any) -> str:
    """Plain text of one message row; ``""`` for anything unreadable.

    A multimodal turn carries a list of parts, and the router only needs the words.
    """
    if not isinstance(message, Mapping):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, (list, tuple)):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Mapping) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return " ".join(parts).strip()
    return ""


def context_excerpt(history: Any, message: str = "", *, max_chars: int = CONTEXT_CHARS) -> str:
    """The turn immediately before this one, as two short labelled lines.

    Core passes ``conversation_history`` to ``pre_llm_call`` (``_collect_pre_llm_call_context``),
    and it may already end with the message being routed now — only that final user row is dropped,
    so an earlier identical request remains valid context. Only the last user turn and the last
    assistant turn are kept: the measurement above says more history is worse, not better.
    """
    if not isinstance(history, (list, tuple)):
        return ""
    # Core passes the turn being routed in `conversation_history`; `user_message`
    # may be a clean persisted override, so identify this row by position, not text.
    current_index = len(history) - 1 if history and isinstance(history[-1], Mapping) \
        and history[-1].get("role") == "user" else None
    turns: dict[str, str] = {}
    for index in range(len(history) - 1, -1, -1):
        row = history[index]
        role = row.get("role") if isinstance(row, Mapping) else None
        if index == current_index or role not in _ROLE_LABELS or role in turns:
            continue
        text = _text_of(row)
        if not text:
            continue
        if len(text) > max_chars:
            text = text[: max_chars - 1].rstrip() + "…"
        turns[role] = text
        if "user" in turns and "assistant" in turns:
            break
    if "user" not in turns:
        return ""
    order = [role for role in ("user", "assistant") if role in turns]
    return "\n".join(f"{_ROLE_LABELS[role]}: {turns[role]}" for role in order)

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUE:
            return True
        if token in _FALSE:
            return False
        return default
    if isinstance(value, int):
        return bool(value)
    return default


def read_env_file(path: Any, name: str) -> str:
    """Value of ``name`` from a dotenv file, or ``""``.

    The gateway process does not inherit the profile's .env into ``os.environ``
    (measured 2026-11-29: the hook loaded with ``keylen=0`` and every router call
    would have 401'd), so the profile's own file is the fallback source.
    """
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, TypeError, ValueError):
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if key.strip().removeprefix("export ").strip() != name:
            continue
        return value.strip().strip('"').strip("'")
    return ""


def as_float(value: Any, default: float) -> float:
    # A bool is an int in Python: float(True) == 1.0 would turn a stray
    # `router_threshold: true` into a full-confidence gate and `router_timeout_s: true`
    # into one second. A numeric setting is a number, not a boolean.
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build_payload(state: str, *, model: str = "") -> dict[str, Any]:
    payload: dict[str, Any] = {
        "state": state,
        "questions": {
            QUESTION: {
                "type": "choice",
                "instructions": INSTRUCTIONS,
                "criteria": dict(CRITERIA),
            }
        },
    }
    if model:
        payload["model"] = model
    return payload


def parse_decision(body: Any) -> tuple[str, Optional[float]]:
    """``(choice, probability of the chosen label)``; ``("", None)`` when unusable.

    ``confidence`` is deliberately ignored: it summarises how concentrated the
    distribution is, so thresholding on it moves the operating point whenever the
    number of options changes.
    """
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", "replace")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, TypeError):
            return "", None
    if not isinstance(body, Mapping):
        return "", None
    answers = body.get("answers")
    node = answers.get(QUESTION) if isinstance(answers, Mapping) else None
    if not isinstance(node, Mapping):
        return "", None
    choice = node.get("choice")
    if not isinstance(choice, str) or choice not in CRITERIA:
        return "", None
    probabilities = node.get("probabilities")
    probability: Optional[float] = None
    if isinstance(probabilities, Mapping):
        for key, value in probabilities.items():
            if str(key) != choice:
                continue
            # A probability must be a JSON number. float(True) is 1.0, so a reply of
            # {"probabilities": {"delegate_parallel": true}} would clear the gate at full
            # confidence; a string is not a number here either. Then reject NaN, Infinity
            # and anything outside 0..1 — NaN compares False against the threshold, so an
            # unguarded float lets it inject a hint.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                probability = None
            else:
                probability = float(value)
                if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
                    probability = None
    return choice, probability


def post_json(url: str, payload: Mapping[str, Any], *, timeout: float, api_key: str = "") -> Any:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


class RouterHook:
    """``pre_llm_call`` callback. Never raises, never blocks a tool."""

    def __init__(
        self,
        get_config: Optional[Callable[[str, Any], Any]] = None,
        poster: Optional[Callable[..., Any]] = None,
        max_depth_loader: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._get_config = get_config
        self._post = poster or post_json
        self._max_depth = max_depth_loader or _core_max_spawn_depth
        self._warned: set[str] = set()
        self._last: dict[str, str] = {}
        #: session_id -> turn key of the turn the router flagged as "split in two".
        self._forced: dict[str, str] = {}
        #: session_id -> (turn, named work-item count) for the split turn.
        self._request_count: dict[str, tuple[str, Optional[int]]] = {}
        #: (session_id, task_id) -> block count, so a retry is allowed but a loop is not.
        self._blocked: dict[tuple[str, str], int] = {}
        #: Same, for a `clarify` on a turn the router already flagged as a split.
        self._ask_blocked: dict[tuple[str, str], int] = {}

    # ---------------------------------------------------------------- settings

    def _setting(self, key: str, default: Any) -> Any:
        if self._get_config is None:
            return default
        try:
            return self._get_config(key, default)
        except Exception as exc:  # a settings read must never break a turn
            self._warn_once(f"config:{key}", f"could not read {key} ({exc}); using {default!r}")
            return default

    def enabled(self) -> bool:
        return as_bool(self._setting("router_enabled", False), False)

    def url(self) -> str:
        raw = self._setting("router_url", DEFAULT_URL)
        return raw.strip() if isinstance(raw, str) and raw.strip() else DEFAULT_URL

    def threshold(self) -> float:
        """The probability gate, always a usable number.

        A NaN threshold makes every comparison False, so the gate silently stops
        rejecting anything (measured 2026-11-30: threshold=NaN injected at p=0.0).
        Clamping was no better: 0 or less let everything through, 2.0 rejected
        everything. Only 0 < t <= 1 is a gate; anything else falls back to the default.
        """
        value = as_float(self._setting("router_threshold", DEFAULT_THRESHOLD), DEFAULT_THRESHOLD)
        if not math.isfinite(value) or not 0.0 < value <= 1.0:
            self._warn_once("threshold:%r" % (value,),
                            "router_threshold=%r is not a probability in (0, 1]; using %s"
                            % (value, DEFAULT_THRESHOLD))
            return DEFAULT_THRESHOLD
        return value

    def timeout(self) -> float:
        """Per-request ceiling. Runs inline on every turn, so it is capped too."""
        value = as_float(self._setting("router_timeout_s", DEFAULT_TIMEOUT_S), DEFAULT_TIMEOUT_S)
        if not math.isfinite(value) or value <= 0:
            return DEFAULT_TIMEOUT_S
        return min(value, MAX_TIMEOUT_S)

    def model(self) -> str:
        raw = self._setting("router_model", "")
        return raw.strip() if isinstance(raw, str) else ""

    def context_enabled(self) -> bool:
        """Whether the previous exchange is prepended to the state (default on)."""
        return as_bool(self._setting("router_context", True), True)

    def skip_machine(self) -> bool:
        """Whether generated notifications/context blocks go unclassified (default on)."""
        return as_bool(self._setting("skip_machine_messages", True), True)

    def skip_nested(self) -> bool:
        """Whether a turn that cannot delegate is left unclassified (default on)."""
        return as_bool(self._setting("skip_nested_turns", True), True)

    def max_spawn_depth(self) -> Optional[int]:
        """Core's spawn-depth cap, or ``None`` when it cannot be read.

        ``None`` means "unknown", and the caller treats that as "can delegate": the
        previous behaviour, not a silent skip, is the safe degradation.
        """
        try:
            return int(self._max_depth())
        except Exception as exc:
            self._warn_once(
                "depth:%s" % type(exc).__name__,
                "could not read delegation.max_spawn_depth (%s); routing child turns as before" % exc)
            return None

    def context_trigger_chars(self) -> int:
        """Longest current message that still gets the previous exchange (0 = always)."""
        value = self._setting("router_context_trigger_chars", CONTEXT_TRIGGER_CHARS)
        if isinstance(value, bool):  # bool is an int; a stray true must not mean "1 char"
            return CONTEXT_TRIGGER_CHARS
        try:
            chars = int(value)
        except (TypeError, ValueError):
            return CONTEXT_TRIGGER_CHARS
        # 0 is the documented "always prepend"; a negative is a typo, not that.
        return CONTEXT_TRIGGER_CHARS if chars < 0 else chars

    def context_chars(self) -> int:
        value = self._setting("router_context_chars", CONTEXT_CHARS)
        if isinstance(value, bool):  # bool is an int; true must not mean "1 char"
            return CONTEXT_CHARS
        try:
            chars = int(value)
        except (TypeError, ValueError):
            return CONTEXT_CHARS
        return chars if chars > 0 else CONTEXT_CHARS

    def api_key(self) -> str:
        """Token from the named environment variable; empty when unset.

        The value is never written to config — the profile's own ``.env`` already
        holds the LM Studio token, and duplicating it into plugin settings would put
        a secret in a file that gets diffed and copied.
        """
        name = self._setting("router_api_key_env", "LM_API_KEY")
        if not isinstance(name, str) or not name.strip():
            return ""
        name = name.strip()
        token = os.environ.get(name, "")
        if token:
            return token
        # Fallback: an explicit dotenv path, then the profile's own, then the home-level.
        profile = os.environ.get("HERMES_PROFILE", "") or ""
        candidates = []
        explicit = self._setting("router_api_key_file", "")
        if isinstance(explicit, str) and explicit.strip():
            candidates.append(Path(explicit.strip()))
        if profile:
            candidates.append(Path.home() / ".hermes" / "profiles" / profile / ".env")
        candidates.append(Path.home() / ".hermes" / ".env")
        for path in candidates:
            token = read_env_file(path, name)
            if token:
                return token
        return ""

    # ------------------------------------------------------------------- ask

    def decide(self, message: str) -> tuple[str, Optional[float]]:
        """Ask the router. Any failure is an abstention, never an exception."""
        try:
            body = self._post(self.url(), build_payload(message, model=self.model()),
                              timeout=self.timeout(), api_key=self.api_key())
        except (urllib.error.URLError, urllib.error.HTTPError, http.client.HTTPException,
                OSError, ValueError) as exc:
            self._warn_once(f"post:{type(exc).__name__}", f"router unavailable ({type(exc).__name__}: {exc})")
            return "", None
        try:
            decision = parse_decision(body)
            if not decision[0]:
                self._warn_once(f"body:{type(body).__name__}",
                                f"router reply had no usable choice (keys={sorted(body)[:5] if isinstance(body, dict) else type(body).__name__})")
            return decision
        except Exception as exc:  # pragma: no cover - defensive
            self._warn_once(f"parse:{type(exc).__name__}", f"router reply unusable ({exc})")
            return "", None

    def state_for(self, message: str, history: Any = None) -> str:
        """The text the router classifies: the message, plus the previous exchange when there is one.

        The skip markers are checked against the message alone (a prior turn may legitimately
        name ``delegate_task``), and a first turn keeps the bare message — that is the shape
        the 20-item benchmark was measured on.
        """
        if not self.context_enabled():
            return message
        # A long request names its own work; prepending history there only moves the
        # confidence around (measured: R08 ask_user 0.46 -> 0.89, same label). The
        # gains are on short elliptical follow-ups, so this is the gate.
        trigger = self.context_trigger_chars()
        if trigger and len((message or "").strip()) > trigger:
            return message
        excerpt = context_excerpt(history, message, max_chars=self.context_chars())
        if not excerpt:
            return message
        return f"{CONTEXT_HEADER}{excerpt}{CONTEXT_ASK}{message}"

    def hint_for(self, message: str, *, state: Optional[str] = None) -> Optional[str]:
        """The context line to inject, or ``None`` when the router has nothing to say."""
        text = (message or "").strip()
        if not text or any(marker in text for marker in _SKIP_MARKERS):
            return None
        # A generated row is not a request to route. Checked against the message, never
        # against the enriched state: the state may legitimately carry a kanban title in
        # the previous exchange while the current message is the user's own ask.
        marker = machine_prefix(text) if self.skip_machine() else ""
        if marker:
            logger.info("tool-routing: %r is a generated row, not a request — not classified", marker)
            return None
        choice, probability = self.decide(state or text)
        threshold = self.threshold()
        if choice != "delegate_parallel":
            logger.info("tool-routing: router said %s (p=%s) — nothing to inject",
                        choice or "nothing", "n/a" if probability is None else f"{probability:.3f}")
            return None
        if probability is None or probability < threshold:
            logger.info("tool-routing: delegate_parallel at p=%s below threshold %s — abstaining",
                        "n/a" if probability is None else f"{probability:.3f}", threshold)
            return None
        logger.info("tool-routing: delegate_parallel at p=%.3f >= %s — injecting",
                    probability, threshold)
        try:
            return HINT.format(prob=probability)
        except (KeyError, IndexError, ValueError) as exc:
            # A stray brace in HINT would otherwise raise on every turn; the hook is
            # fail-open, so say it once and inject nothing.
            self._warn_once(f"hint:{type(exc).__name__}", f"hint template unusable ({exc})")
            return None

    # ------------------------------------------------------------------ hook

    def on_pre_llm_call(self, **kwargs: Any) -> Optional[dict[str, Any]]:
        if not self.enabled():
            # The documented default is off; the load-time diagnosis (WARNING only when
            # enabled) is the place that would catch a half-configured router, so this
            # path stays silent instead of warning for every section-only profile.
            return None
        session_id = str(kwargs.get("session_id") or "")
        message = kwargs.get("user_message") or ""
        if not isinstance(message, str):
            return None
        # A delegate child at the leaf depth cannot call delegate_task at all, so the
        # only thing this turn could get is an instruction to call a forbidden tool.
        # Measured 2026-12-08 on the live profile: max_spawn_depth=1, 6 of 104 injections
        # were child turns, and children made 0 delegate_task calls (0 guard refusals).
        # `platform` is the signal, not `parent_session_id` (also set on resume/branch).
        if self.skip_nested() and str(kwargs.get("platform") or "") == _CHILD_PLATFORM:
            depth = self.max_spawn_depth()
            if depth is not None and depth <= 1:
                logger.info("tool-routing: subagent turn at max_spawn_depth=%d cannot delegate — "
                            "not classified (session=%s)", depth, session_id or "-")
                return None
        # One unpacked user message can reach this hook twice (retry, resume); the
        # second injection would only repeat the same paragraph. Scoped to the turn:
        # keyed by the message alone, a user who repeats the same request in a later
        # turn got no router call and no hint at all (measured 2026-11-30).
        turn = self._turn_key(kwargs)
        fingerprint = f"{turn}|{len(message)}:{hash(message)}"
        if session_id and self._last.get(session_id) == fingerprint:
            return None
        hint = self.hint_for(
            message,
            state=self.state_for(message, kwargs.get("conversation_history")),
        )
        if hint is None:
            return None
        if session_id:
            self._remember(self._last, session_id, fingerprint)
            self._remember(self._forced, session_id, turn)
            self._remember(self._request_count, session_id, (turn, named_count(message)))
        logger.info("tool-routing: injected delegate_parallel hint (session=%s)", session_id or "-")
        return {"context": hint}

    def on_pre_tool_call(self, **kwargs: Any) -> Optional[dict[str, Any]]:
        """Block a ``delegate_task`` that collapsed the split or padded it with a placeholder.

        This is the constraint the plugin's own tool could not carry: a plugin handler
        never receives ``parent_agent``, so it cannot delegate, but it can refuse a
        call that collapses the split into one task, or that pads a two-way split with
        a filler third entry (measured 2026-12-06: a goal that read ``"dummy"``).
        Three-or-more real tasks are legitimate (a request that names three subtasks),
        so the arity test is ``>= 2`` rather than ``== 2``. When the request names an
        explicit count ("2つ", "3本", "two"), a ``tasks`` array longer than that is also
        blocked: the extra entry is usually the final summary, which belongs to the
        parent. A request with no parseable count keeps the arity/filler checks only.
        Up to ``SPLIT_BLOCK_LIMIT`` blocks per turn — the retry with real tasks passes;
        the limit lets a model that cannot fix the shape finish instead of looping.
        """
        if not self.enabled():
            return None
        name = str(kwargs.get("tool_name") or "")
        session_id = str(kwargs.get("session_id") or "")
        turn = self._turn_key(kwargs)
        # A split turn that ends in a question: the router said "delegate_parallel" and the
        # model asked the user instead. Redirect once, then let the question through.
        if (name == "clarify" and as_bool(self._setting("ask_guard", True), True)
                and self._forced.get(session_id, None) == turn):
            key = (session_id, turn)
            count = self._ask_blocked.get(key, 0)
            if count < ASK_BLOCK_LIMIT:
                self._remember(self._ask_blocked, key, count + 1)
                logger.info("tool-routing: blocked a clarify on a split turn (session=%s)",
                            session_id or "-")
                return {"action": "block", "message": ASK_BLOCK}
        if name != "delegate_task":
            return None
        # Scoped to the turn, not the session: a split turn must not keep refusing a
        # legitimate one-task delegation several turns later (measured 2026-11-29).
        if self._forced.get(session_id, None) != turn:
            return None
        args = kwargs.get("args")
        tasks = args.get("tasks") if isinstance(args, Mapping) else None
        stored_turn, named = self._request_count.get(session_id, ("", None))
        if stored_turn != turn:
            named = None
        if isinstance(tasks, list) and named is not None and len(tasks) > named:
            return self._split_block(session_id, turn, tasks, named=named)
        if isinstance(tasks, list) and len(tasks) >= 2 and not _has_filler(tasks):
            return None
        return self._split_block(session_id, turn, tasks)

    def _split_block(self, session_id: str, turn: str, tasks: Any,
                     named: Optional[int] = None) -> Optional[dict[str, Any]]:
        key = (session_id, turn)
        count = self._blocked.get(key, 0)
        if count >= SPLIT_BLOCK_LIMIT:
            logger.info("tool-routing: letting a malformed delegate_task through after %d blocks "
                        "(session=%s)", count, session_id or "-")
            return None
        self._remember(self._blocked, key, count + 1)
        shape = f"{len(tasks)} task(s)" if isinstance(tasks, list) else type(tasks).__name__
        logger.info("tool-routing: blocked a delegate_task on a split turn (%s, attempt %d, session=%s)",
                    shape, count + 1, session_id or "-")
        return {"action": "block", "message": split_block_message(tasks, named=named)}

    @staticmethod
    def _turn_key(kwargs: Mapping[str, Any]) -> str:
        """The turn a hook call belongs to.

        Both ``pre_llm_call`` and ``pre_tool_call`` receive ``turn_id``
        (``agent/turn_context.py`` / ``agent/inline_tool_executors.py:tool_hook_ids``),
        so the flag set at injection time expires when the turn ends. ``task_id`` is the
        fallback for a call path that carries no turn id.
        """
        return str(kwargs.get("turn_id") or kwargs.get("task_id") or "")

    @staticmethod
    def _remember(table: dict, key: Any, value: Any, limit: int = STATE_LIMIT) -> None:
        """Upsert and evict the oldest single entry; never clear the whole table."""
        if key in table:
            table.pop(key)
        table[key] = value
        while len(table) > limit:
            table.pop(next(iter(table)))

    def _warn_once(self, key: str, text: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        logger.warning("tool-routing: %s", text)


def register(ctx: Any) -> Optional[RouterHook]:
    """Register the hook. A host without ``register_hook`` is not an error."""
    getter = getattr(ctx, "get_config", None)
    hook = RouterHook(get_config=getter if callable(getter) else None)
    try:
        ctx.register_hook("pre_llm_call", hook.on_pre_llm_call)
        ctx.register_hook("pre_tool_call", hook.on_pre_tool_call)
    except Exception as exc:  # never break plugin load over the router
        logger.warning("tool-routing: could not register the router hooks (%s: %s)", type(exc).__name__, exc)
        return None
    logger.info("tool-routing: registered pre_llm_call router hook (enabled=%s, url=%s)",
                hook.enabled(), hook.url())
    return hook
