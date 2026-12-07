"""Unit tests for tool-routing's text resolution and register contract.

Dependency-free (stdlib unittest): pytest is absent from Hermes' own venv.

  PYTHONPATH=~/.hermes/hermes-agent \
    ~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

import section as section_mod  # noqa: E402  (path set above)


def _load_register():
    """Load __init__.py the way a directory plugin does: not as a package."""
    spec = importlib.util.spec_from_file_location("lang_prompt_plugin", PLUGIN_DIR / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.register


def _reader(settings):
    def get_config(key, default=None):
        return settings.get(key, default)

    return get_config


class RecordingCtx:
    def __init__(self, settings=None):
        self.settings = dict(settings or {})
        self.calls = []

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_system_prompt_section(self, section_id, content, *, position, max_chars):
        self.calls.append(
            {"id": section_id, "content": content, "position": position, "max_chars": max_chars}
        )
        return "registration"

    def register_hook(self, name, callback, **kwargs):
        self.calls.append({"hook": name})


class DefaultTextTests(unittest.TestCase):
    def test_shipped_default_has_the_three_branches(self):
        text = section_mod.read_default()
        self.assertIn("delegate_task", text)      # branch 1: parallel split
        self.assertIn("tool_call", text)          # branch 2: deferred tool
        self.assertIn("ask before acting", text)  # branch 3: user-only facts
        self.assertLess(len(text), section_mod.MAX_CHARS_CEILING)
        self.assertEqual(text, text.strip())

    def test_each_branch_is_a_single_line(self):
        """One rule per line: the measured wording is three bullets, no prose."""
        bullets = [ln for ln in section_mod.read_default().splitlines() if ln.startswith("- ")]
        self.assertEqual(len(bullets), 3)

    def test_the_bridge_rule_is_conditional_on_tool_call_being_offered(self):
        """Review finding 2026-12-08: with ``tools.tool_search.enabled: off`` core adds no
        bridge tools, so ``tool_call`` is not a tool at all and an unconditional "always
        route mcp__ names through tool_call" would pick a call the session cannot make.
        The default must name both sides."""
        text = section_mod.read_default()
        self.assertIn("when `tool_call` is among this session's tools", text)
        self.assertIn("call it by its own name", text)
        self.assertNotIn("is always deferred", text)

    def test_missing_default_file_raises_loudly(self):
        with self.assertRaises(OSError):
            section_mod.read_default(PLUGIN_DIR / "does-not-exist.md")


class NormalizeAndClipTests(unittest.TestCase):
    def test_normalize_collapses_crlf_and_strips(self):
        self.assertEqual(section_mod.normalize("a\r\nb\rc\n\n"), "a\nb\nc")

    def test_clip_is_a_noop_under_the_limit(self):
        self.assertEqual(section_mod.clip("abc", 10), "abc")

    def test_clip_truncates_at_a_line_boundary(self):
        self.assertEqual(section_mod.clip("aaaa\nbbbb\ncccc", 12), "aaaa\nbbbb")

    def test_clip_falls_back_to_a_hard_cut_without_newlines(self):
        self.assertEqual(section_mod.clip("abcdefghij", 4), "abcd")

    def test_clip_tolerates_non_positive_limits(self):
        self.assertEqual(section_mod.clip("abc", 0), "abc")


class BooleanSettingTests(unittest.TestCase):
    def test_string_booleans(self):
        self.assertTrue(section_mod.as_bool("true", False))
        self.assertTrue(section_mod.as_bool(" YES ", False))
        self.assertFalse(section_mod.as_bool("off", True))
        self.assertFalse(section_mod.as_bool("0", True))

    def test_garbage_falls_back_to_the_default(self):
        self.assertTrue(section_mod.as_bool("maybe", True))
        self.assertFalse(section_mod.as_bool(None, False))


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.default = "DEFAULT RULE"

    def _section(self, settings, warn=None):
        return section_mod.PromptSection(
            get_config=_reader(settings),
            default_text=self.default,
            warn=warn or (lambda message: None),
        )

    def test_no_settings_uses_the_default(self):
        source = section_mod.PromptSection(get_config=None, default_text=self.default)
        self.assertEqual(source.resolve_text(), self.default)
        self.assertEqual(source.render({"session_id": "s"}), self.default)

    def test_inline_text_overrides_the_default(self):
        source = self._section({"text": "  INLINE  "})
        self.assertEqual(source.resolve_text(), "INLINE")

    def test_text_file_overrides_inline_text(self):
        path = self.tmp / "rule.md"
        path.write_text("FROM FILE\r\n", encoding="utf-8")
        source = self._section({"text": "INLINE", "text_file": str(path)})
        self.assertEqual(source.resolve_text(), "FROM FILE")

    def test_unreadable_text_file_falls_back_to_inline_and_warns_once(self):
        warnings = []
        source = self._section(
            {"text": "INLINE", "text_file": str(self.tmp / "missing.md")},
            warn=warnings.append,
        )
        self.assertEqual(source.render({}), "INLINE")
        self.assertEqual(source.render({}), "INLINE")
        self.assertEqual(len(warnings), 1)

    def test_relative_text_file_is_ignored(self):
        warnings = []
        source = self._section({"text": "INLINE", "text_file": "rule.md"},
                               warn=warnings.append)
        self.assertEqual(source.resolve_text(), "INLINE")
        self.assertEqual(len(warnings), 1)
        self.assertIn("absolute", warnings[0])

    def test_empty_text_file_falls_back_to_the_default(self):
        path = self.tmp / "empty.md"
        path.write_text("   \n", encoding="utf-8")
        source = self._section({"text_file": str(path)})
        self.assertEqual(source.resolve_text(), self.default)

    def test_tilde_is_expanded_against_home(self):
        (self.tmp / "home.md").write_text("HOME RULE", encoding="utf-8")
        source = self._section({"text_file": "~/home.md"})
        with mock.patch.dict("os.environ", {"HOME": str(self.tmp)}):
            self.assertEqual(source.resolve_text(), "HOME RULE")

    def test_max_chars_is_clamped_and_validated(self):
        self.assertEqual(self._section({"max_chars": "1200"}).max_chars(), 1200)
        self.assertEqual(self._section({"max_chars": 99_999}).max_chars(), section_mod.MAX_CHARS_CEILING)
        self.assertEqual(self._section({"max_chars": 0}).max_chars(), section_mod.DEFAULT_MAX_CHARS)
        self.assertEqual(self._section({"max_chars": -5}).max_chars(), section_mod.DEFAULT_MAX_CHARS)
        self.assertEqual(self._section({"max_chars": "lots"}).max_chars(), section_mod.DEFAULT_MAX_CHARS)
        self.assertEqual(self._section({"max_chars": True}).max_chars(), section_mod.DEFAULT_MAX_CHARS)

    def test_an_undecodable_text_file_falls_back_within_max_chars(self):
        path = self.tmp / "bad.md"
        path.write_bytes(b"\xff\xfe\x00bad")
        warnings = []
        source = section_mod.PromptSection(
            get_config=_reader({"max_chars": 50, "text_file": str(path)}),
            default_text="D" * 200,
            warn=warnings.append,
        )
        rendered = source.render({})
        self.assertLessEqual(len(rendered), 50)
        self.assertTrue(any("could not be read" in warning for warning in warnings))

    def test_render_clips_and_warns_instead_of_regressing_to_the_default(self):
        warnings = []
        source = self._section({"text": "line one\nline two\nline three", "max_chars": 12},
                               warn=warnings.append)
        rendered = source.render({})
        self.assertEqual(rendered, "line one")
        self.assertEqual(len(warnings), 1)
        self.assertIn("max_chars=12", warnings[0])

    def test_render_survives_a_raising_config_reader(self):
        def boom(key, default=None):
            raise RuntimeError("config backend down")

        source = section_mod.PromptSection(get_config=boom, default_text=self.default,
                                           warn=lambda message, args: None)
        self.assertEqual(source.render({}), self.default)


class RegisterContractTests(unittest.TestCase):
    def setUp(self):
        self.register = _load_register()

    def test_registers_the_stable_id_position_and_ceiling(self):
        ctx = RecordingCtx({"max_chars": 900})
        self.register(ctx)
        sections = [call for call in ctx.calls if "id" in call]
        self.assertEqual(len(sections), 1)
        call = sections[0]
        self.assertEqual(call["id"], "tool-routing.routing-rules")
        self.assertEqual(call["position"], "after_memory")
        self.assertEqual(call["max_chars"], 900)
        self.assertIn("tool_call", call["content"]({"session_id": "s"}))

    def test_id_is_accepted_by_the_core_pattern(self):
        import re

        # hermes_cli/plugins_dispatch.py::_SYSTEM_PROMPT_SECTION_ID_RE
        pattern = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
        self.assertIsNotNone(pattern.fullmatch(section_mod.SECTION_ID))

    def test_disabled_setting_skips_the_section_but_keeps_the_router_hooks(self):
        ctx = RecordingCtx({"enabled": False})
        self.register(ctx)
        self.assertEqual([call for call in ctx.calls if "id" in call], [])
        self.assertEqual([call["hook"] for call in ctx.calls if "hook" in call],
                         ["pre_llm_call", "pre_tool_call"])

    def test_ctx_without_get_config_still_registers_the_default(self):
        class Bare:
            def __init__(self):
                self.calls = []

            def register_system_prompt_section(self, section_id, content, *, position, max_chars):
                self.calls.append(section_id)

        ctx = Bare()
        self.register(ctx)
        self.assertEqual(ctx.calls, [section_mod.SECTION_ID])


if __name__ == "__main__":
    unittest.main(verbosity=2)