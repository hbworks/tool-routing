"""Tests for audit_traffic (local-only, same dir).

Builds a throw-away state.db with the four shapes the audit must tell apart. No
network, no real profile: the depth predicate is monkeypatched so the test never
reads the user's config.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import audit_traffic  # noqa: E402
import router_hook  # noqa: E402  - the module main() imports

HINT = "Routing check: this request splits into independent subtasks (router: delegate_parallel, p=0.90)."


def build(db: pathlib.Path, rows: list[tuple]) -> None:
    """rows: (session_source, injected, display_kind, age_seconds)"""
    conn = sqlite3.connect(db)
    conn.execute("create table sessions (id text primary key, source text, "
                 "parent_session_id text)")
    conn.execute("create table messages (session_id text, role text, content text, "
                 "api_content text, display_kind text, timestamp real)")
    now = time.time()
    for index, (source, injected, display_kind, age) in enumerate(rows):
        sid = "s%d" % index
        conn.execute("insert into sessions (id, source, parent_session_id) values (?,?,?)",
                     (sid, source, "parent" if source == "subagent" else ""))
        conn.execute("insert into messages (session_id, role, content, api_content, "
                     "display_kind, timestamp) values (?,?,?,?,?,?)",
                     (sid, "user", "依頼", HINT if injected else "ふつうの依頼です", display_kind, now - age))
    conn.commit()
    conn.close()


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.tmp.name) / "state.db"
        self._depth = router_hook.RouterHook.max_spawn_depth
        router_hook.RouterHook.max_spawn_depth = lambda self: 1

    def tearDown(self):
        router_hook.RouterHook.max_spawn_depth = self._depth
        self.tmp.cleanup()

    def run_audit(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = audit_traffic.main(["p", "--db", str(self.db), *args])
        return code, out.getvalue()

    def test_generated_and_child_injections_fail(self):
        build(self.db, [("subagent", True, "", 10), ("bot_room", True, "", 10),
                        ("desktop", True, "", 10), ("subagent", False, "", 10)])
        code, out = self.run_audit("--since", "2000-01-01")
        self.assertEqual(code, 1, out)
        self.assertIn("V1 generated row injected : 1", out)
        self.assertIn("V2 child (cannot delegate): 1", out)

    def test_a_clean_window_passes(self):
        build(self.db, [("desktop", True, "", 10), ("subagent", False, "", 10)])
        code, out = self.run_audit("--since", "2000-01-01")
        self.assertEqual(code, 0, out)
        self.assertIn("RESULT: PASS", out)

    def test_a_display_kind_alone_marks_a_row_generated(self):
        build(self.db, [("desktop", True, "internal_notification", 10)])
        code, out = self.run_audit("--since", "2000-01-01")
        self.assertEqual(code, 1, out)
        self.assertIn("V1 generated row injected : 1", out)
        self.assertIn("V2 child (cannot delegate): 0", out)

    def test_rows_before_the_window_are_excluded(self):
        build(self.db, [("subagent", True, "", 60 * 60 * 24 * 30)])
        code, out = self.run_audit("--since", "2000-01-01", "--list")
        self.assertEqual(code, 1, out)          # inside a wide window
        code, out = self.run_audit("--since", "2000-01-01T00:00:00")
        self.assertEqual(code, 1)
        code, out = self.run_audit()             # default 7-day window
        self.assertEqual(code, 0, out)
        self.assertIn("RESULT: PASS", out)
        self.assertIn("all-time injections=1", out)

    def test_raising_the_depth_makes_v2_informational(self):
        router_hook.RouterHook.max_spawn_depth = lambda self: 2
        build(self.db, [("subagent", True, "", 10)])
        code, out = self.run_audit("--since", "2000-01-01")
        self.assertEqual(code, 0, out)           # a child turn becomes routable, not a failure
        self.assertIn("V2 child (cannot delegate): 0", out)
        self.assertIn("allows nested spawning, so V2 is informational", out)

    def test_a_broken_marker_exits_two_instead_of_passing(self):
        build(self.db, [("desktop", False, "", 10)])   # no hint anywhere
        code, _ = self.run_audit("--since", "2000-01-01")
        self.assertEqual(code, 2)

    def test_a_missing_db_exits_two(self):
        code = audit_traffic.main(["p", "--db", str(pathlib.Path(self.tmp.name) / "nope.db")])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
