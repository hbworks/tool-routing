"""delegate_parallel: the schema carries the constraint prose could not."""

import unittest

import parallel


class BuildTasksTests(unittest.TestCase):
    def test_exactly_two_tasks(self):
        tasks = parallel.build_tasks("run tests", "update readme")
        self.assertEqual([t["goal"] for t in tasks], ["run tests", "update readme"])
        self.assertEqual(len(tasks), 2)

    def test_shared_context_is_repeated(self):
        tasks = parallel.build_tasks("a", "b", "repo at /x")
        self.assertEqual([t["context"] for t in tasks], ["repo at /x", "repo at /x"])

    def test_blank_context_is_omitted(self):
        self.assertNotIn("context", parallel.build_tasks("a", "b", "   ")[0])


class RunTests(unittest.TestCase):
    def test_calls_delegate_once_with_two_tasks(self):
        seen = {}

        def fake_delegate(tasks, parent_agent):
            seen["tasks"] = tasks
            seen["agent"] = parent_agent
            return "ok"

        out = parallel.run({"goal_a": "a", "goal_b": "b"}, parent_agent=object(), delegate=fake_delegate)
        self.assertEqual(out, "ok")
        self.assertEqual(len(seen["tasks"]), 2)

    def test_missing_goal_is_refused(self):
        out = parallel.run({"goal_a": "a"}, parent_agent=object(), delegate=lambda **_: "x")
        self.assertIn("error", out)

    def test_missing_parent_is_refused(self):
        out = parallel.run({"goal_a": "a", "goal_b": "b"}, delegate=lambda **_: "x")
        self.assertIn("error", out)

    def test_delegate_exception_becomes_an_error(self):
        def boom(**_):
            raise RuntimeError("nope")

        out = parallel.run({"goal_a": "a", "goal_b": "b"}, parent_agent=object(), delegate=boom)
        self.assertIn("delegate_parallel failed", out["error"])


if __name__ == "__main__":
    unittest.main()
