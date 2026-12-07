"""Unit tests for the measurement script's probability validator.

`measure_router` prints the delegate_parallel probability alongside the chosen
label. That value comes straight from the endpoint, so it needs the same
bool/string/NaN/range checks as `router_hook.parse_decision`.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import measure_router  # noqa: E402  (path set above)


class ProbabilityTests(unittest.TestCase):
    def test_accepts_numbers_in_range(self):
        self.assertEqual(measure_router._probability(0.65), 0.65)
        self.assertEqual(measure_router._probability(1), 1.0)
        self.assertEqual(measure_router._probability(0), 0.0)

    def test_rejects_bool_strings_and_non_finite(self):
        for value in (True, False, "0.9", None, float("nan"), float("inf"), 1.5, -0.1):
            self.assertIsNone(measure_router._probability(value), value)


if __name__ == "__main__":
    unittest.main()
