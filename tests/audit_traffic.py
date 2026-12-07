"""Audit one profile's routed turns: did the router act on a turn it must not?

A manual check, not a CI test: it needs one profile's ``state.db``. The contract it
checks is versioned with the plugin, and ``tests/test_audit_traffic.py`` covers the
logic on throw-away DBs (no profile, no network):

  V1  A structurally generated row got a hint. Core's own fields decide what is
      generated — ``sessions.source`` in {bot_room, kanban} or a non-empty
      ``messages.display_kind`` — never this plugin's prefix list, so the audit is an
      independent oracle for "a new input surface appeared".
  V2  A delegate child at a depth core gives no room to spawn got a hint. This owns
      ``sessions.source = subagent`` (not V1) and reads ``delegation.max_spawn_depth``
      through the plugin's own reader, so raising the depth turns V2 from a failure
      into information instead of a lie.

Evidence lives in ``messages.api_content``: the ``pre_llm_call`` hint is appended to the
outgoing user message, so it is in the DB even though ``content`` never shows it.

    python3 tests/audit_traffic.py <profile>
    python3 tests/audit_traffic.py <profile> --since 2026-12-08T03:28 --list

Exit: 0 clean window, 1 violation in the window, 2 the audit itself is unusable
(missing DB, or the hint marker no longer matches any row — a silent instrument must
never report "clean").
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import pathlib
import sqlite3
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

#: Stable part of the injected hint's first line. If this stops matching, the audit
#: says so (exit 2) instead of reporting zero violations from a broken instrument.
MARKER = "Routing check:"

#: Sources core uses for rows that no human typed. ``subagent`` is deliberately NOT
#: here: a child turn is judged by V2, which reads the spawn depth, so raising
#: ``max_spawn_depth`` turns it from a violation into a legitimate route instead of a
#: permanent false failure.
GENERATED_SOURCES = ("bot_room", "kanban")

DEFAULT_WINDOW_DAYS = 7


def profile_db(profile: str) -> pathlib.Path:
    return pathlib.Path.home() / ".hermes" / "profiles" / profile / "state.db"


def rows(db_path: pathlib.Path, since: float) -> list[sqlite3.Row]:
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "select m.session_id, m.timestamp as ts, m.api_content, m.display_kind, s.source "
        "from messages m join sessions s on s.id = m.session_id "
        "where m.role = 'user' and m.api_content is not null and m.api_content <> '' "
        "and m.timestamp >= ? order by m.timestamp",
        (since,)).fetchall()


def classify(row: sqlite3.Row, depth: int) -> tuple[bool, bool, bool]:
    """``(injected, v1_generated, v2_child)`` for one user row."""
    injected = MARKER in (row["api_content"] or "")
    source = row["source"] or ""
    generated = source in GENERATED_SOURCES or bool(row["display_kind"])
    child = source == "subagent" and depth <= 1
    return injected, injected and generated, injected and child


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", help="Hermes profile name (reads <home>/state.db)")
    parser.add_argument("--db", default="", help="explicit state.db path (copied DB, tests)")
    parser.add_argument("--since", default="",
                        help="ISO date or date-time; default: %d days ago" % DEFAULT_WINDOW_DAYS)
    parser.add_argument("--list", action="store_true", help="list violating session ids")
    args = parser.parse_args(argv)

    db_path = pathlib.Path(args.db).expanduser() if args.db else profile_db(args.profile)
    if not db_path.is_file():
        print("no state.db for profile %r (%s)" % (args.profile, db_path), file=sys.stderr)
        return 2

    if args.since:
        try:
            since_dt = dt.datetime.fromisoformat(args.since)
        except ValueError:
            print("--since must be ISO (2026-12-08 or 2026-12-08T03:28)", file=sys.stderr)
            return 2
    else:
        since_dt = dt.datetime.now() - dt.timedelta(days=DEFAULT_WINDOW_DAYS)
    since = since_dt.timestamp()

    os.environ.setdefault("HERMES_HOME", str(db_path.parent))
    import router_hook  # noqa: E402  - the single source for the depth predicate
    depth = router_hook.RouterHook(get_config=lambda k, d=None: d).max_spawn_depth()
    window = rows(db_path, since)

    counts = {"rows": len(window), "injected": 0, "v1": 0, "v2": 0}
    v1_ids, v2_ids = [], []
    for row in window:
        injected, v1, v2 = classify(row, depth if depth is not None else 1)
        counts["injected"] += injected
        counts["v1"] += v1
        counts["v2"] += v2
        if v1:
            v1_ids.append(row["session_id"])
        if v2:
            v2_ids.append(row["session_id"])

    # An instrument that cannot see its own signal must not report "clean".
    all_injected = sum(1 for r in rows(db_path, 0) if MARKER in (r["api_content"] or ""))
    if all_injected == 0:
        print("hint marker %r matches no row in %s — the hint text probably changed; "
              "update MARKER before trusting this verdict" % (MARKER, db_path), file=sys.stderr)
        return 2

    print("profile=%s db=%s" % (args.profile, db_path))
    print("window=%s .. now  max_spawn_depth=%s" % (since_dt.strftime("%Y-%m-%d %H:%M"),
                                                    "unreadable" if depth is None else depth))
    print("rows=%(rows)d injected=%(injected)d" % counts)
    print("  V1 generated row injected : %(v1)d" % counts)
    print("  V2 child (cannot delegate): %(v2)d" % counts)
    print("all-time injections=%d (history predating a fix stays in this number)" % all_injected)
    if args.list:
        for sid in v1_ids:
            print("  V1 %s" % sid)
        for sid in v2_ids:
            print("  V2 %s" % sid)

    v2_gate = depth is not None and depth <= 1
    fail = counts["v1"] > 0 or (v2_gate and counts["v2"] > 0)
    if depth is not None and depth > 1:
        print("note: max_spawn_depth=%d allows nested spawning, so V2 is informational" % depth)
    print("RESULT:", "FAIL" if fail else "PASS")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
