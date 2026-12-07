"""Regression tests for the live-check output parser.

`hermes chat -q --oneshot` prints `session_id: local-…` to stderr
(`cli_single_query.py`), so the old `セッション:`/stdout regex made every live
check fail before it could look at the section log.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import verify_live  # noqa: E402  (path set above)

SESSION = "local-" + "a" * 64


class ParseSessionIdTests(unittest.TestCase):
    def test_reads_the_stderr_line(self):
        self.assertEqual(verify_live.parse_session_id("", f"\nsession_id: {SESSION}\n"), SESSION)

    def test_reads_stdout_when_stderr_has_nothing(self):
        self.assertEqual(verify_live.parse_session_id("", f"session_id: {SESSION}"), SESSION)

    def test_rejects_a_non_local_id(self):
        self.assertIsNone(verify_live.parse_session_id("session_id: not-a-local-id"))

    def test_reads_the_japanese_banner_too(self):
        self.assertEqual(verify_live.parse_session_id(f"セッション: {SESSION}"), SESSION)


if __name__ == "__main__":
    unittest.main()
