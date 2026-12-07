"""Router hook tests: the gate arithmetic, the failure modes, and the skip rules.

No network and no model: the poster is injected, so a decision is a dict.
"""

import unittest

import router_hook


def reply(choice, probabilities=None, confidence=0.5):
    return {"answers": {"action": {"choice": choice, "confidence": confidence,
                                   "probabilities": probabilities or {}}}}


def config(**settings):
    def getter(key, default=None):
        return settings.get(key, default)
    return getter


class SettingsTests(unittest.TestCase):
    def test_disabled_by_default(self):
        self.assertFalse(router_hook.RouterHook(get_config=config()).enabled())

    def test_enabled_reads_string_booleans(self):
        self.assertTrue(router_hook.RouterHook(get_config=config(router_enabled="true")).enabled())
        self.assertFalse(router_hook.RouterHook(get_config=config(router_enabled="off")).enabled())

    def test_an_unusable_threshold_falls_back_instead_of_clamping(self):
        # Clamping was the old contract and it was worse: 5 became "reject everything",
        # -1 became "accept everything", NaN slipped past both comparisons entirely.
        # Only 0 < t <= 1 is a gate; anything else is the documented default.
        for value in (5, -1, 0, float("nan"), "x"):
            self.assertEqual(
                router_hook.RouterHook(get_config=config(router_threshold=value)).threshold(),
                router_hook.DEFAULT_THRESHOLD, value)

    def test_timeout_falls_back_when_not_positive(self):
        self.assertEqual(router_hook.RouterHook(get_config=config(router_timeout_s=0)).timeout(), 2.0)

    def test_url_falls_back_when_blank(self):
        self.assertEqual(router_hook.RouterHook(get_config=config(router_url="  ")).url(), router_hook.DEFAULT_URL)

    def test_a_raising_config_getter_does_not_break_the_hook(self):
        def boom(key, default=None):
            raise RuntimeError("config unavailable")
        hook = router_hook.RouterHook(get_config=boom)
        self.assertFalse(hook.enabled())
        self.assertEqual(hook.threshold(), router_hook.DEFAULT_THRESHOLD)


class NamedCountTests(unittest.TestCase):
    def test_japanese_counts(self):
        self.assertEqual(router_hook.named_count("2つに分けて並列で"), 2)
        self.assertEqual(router_hook.named_count("3本の記事を1本ずつ別のエージェントに"), 3)
        self.assertEqual(router_hook.named_count("2つの子エージェントに分けて"), 2)
        self.assertEqual(router_hook.named_count("三つに分けて"), 3)

    def test_english_counts(self):
        self.assertEqual(router_hook.named_count("split into two parallel tasks"), 2)

    def test_english_digit_counts(self):
        # Review finding 2026-12-08: the digit form was missed, so "Split into 2 tasks"
        # returned None and the over-split check never fired on it.
        self.assertEqual(router_hook.named_count("Split into 2 tasks"), 2)
        self.assertEqual(router_hook.named_count("Split into 3 files and compare them"), 3)
        self.assertEqual(router_hook.named_count("split the work into 4 sub-tasks"), 4)

    def test_english_digit_counts_need_a_work_item_noun(self):
        # A bare number is not a total: "2" alone, a version, or a date must stay None.
        self.assertIsNone(router_hook.named_count("do 2 of them in parallel"))
        self.assertIsNone(router_hook.named_count("update to v2 tasks naming"))
        self.assertIsNone(router_hook.named_count("10 tasks in parallel"))
        # "each"/"apiece" is a per-item rate, like "ずつ": not a total.
        self.assertIsNone(router_hook.named_count("2 tasks each"))
        self.assertIsNone(router_hook.named_count("retry 3 times then compare"))

    def test_no_or_open_ended_count(self):
        self.assertIsNone(router_hook.named_count("並列でお願い"))
        self.assertIsNone(router_hook.named_count("2件以上に分けて"))
        self.assertIsNone(router_hook.named_count("1本ずつ別のエージェントに"))
        self.assertIsNone(router_hook.named_count(None))


class ParseTests(unittest.TestCase):
    def test_reads_the_chosen_labels_probability(self):
        self.assertEqual(router_hook.parse_decision(reply("delegate_parallel", {"delegate_parallel": 0.84})),
                         ("delegate_parallel", 0.84))

    def test_ignores_confidence(self):
        choice, prob = router_hook.parse_decision(
            reply("ask_user", {"ask_user": 0.2, "single_tool": 0.8}, confidence=0.99))
        self.assertEqual((choice, prob), ("ask_user", 0.2))

    def test_unknown_choice_or_missing_body_abstains(self):
        for body in (None, {}, {"answers": {}}, {"answers": {"action": {"choice": "kanban"}}}, reply("delegate_parallel")):
            choice, prob = router_hook.parse_decision(body)
            if body == reply("delegate_parallel"):
                self.assertEqual((choice, prob), ("delegate_parallel", None))
            else:
                self.assertEqual((choice, prob), ("", None), body)


class HintTests(unittest.TestCase):
    def setUp(self):
        self.poster = lambda url, payload, timeout, api_key='': reply("delegate_parallel", {"delegate_parallel": 0.9})
        self.hook = router_hook.RouterHook(
            get_config=config(router_enabled=True), poster=self.poster)

    def test_delegate_class_above_threshold_injects_english_imperative(self):
        hint = self.hook.hint_for("テストと README 更新を2つに分けて並列で")
        self.assertIn("delegate_parallel", hint)      # what the router detected
        self.assertIn("`delegate_task`", hint)        # what the model must call
        self.assertIn("two", hint)
        self.assertNotIn("goal_a", hint)              # the plugin tool is gone
        self.assertIn("Do not", hint)

    def test_the_hint_keeps_the_final_summary_in_the_parent(self):
        hint = self.hook.hint_for("テストと README 更新を2つに分けて並列で")
        self.assertIn("final summary", hint)
        self.assertIn("do not add an entry", hint)

    def test_below_threshold_injects_nothing(self):
        self.hook._post = lambda url, payload, timeout, api_key='': reply("delegate_parallel", {"delegate_parallel": 0.4})
        self.assertIsNone(self.hook.hint_for("2つに分けて並列で"))

    def test_other_classes_inject_nothing(self):
        self.hook._post = lambda url, payload, timeout, api_key='': reply("ask_user", {"ask_user": 0.9})
        self.assertIsNone(self.hook.hint_for("担当者にメールして"))

    def test_a_message_that_already_names_the_tool_is_left_alone(self):
        called = []
        self.hook._post = lambda url, payload, timeout, api_key='': called.append(1)
        self.assertIsNone(self.hook.hint_for("delegate_task で2つに分けて"))
        self.assertEqual(called, [])

    def test_router_failure_is_an_abstention(self):
        def boom(url, payload, timeout, api_key=""):
            raise OSError("connection refused")
        self.hook._post = boom
        self.assertIsNone(self.hook.hint_for("2つに分けて並列で"))

    def test_a_malformed_http_reply_is_an_abstention_too(self):
        # http.client.HTTPException is not an OSError, so it escaped the handler and
        # propagated out of pre_llm_call (found in review, 2026-12-06).
        import http.client

        def boom(url, payload, timeout, api_key=""):
            raise http.client.BadStatusLine("garbage")
        self.hook._post = boom
        self.assertIsNone(self.hook.hint_for("2つに分けて並列で"))

    def test_the_token_comes_from_the_named_env_var(self):
        import os
        seen = {}

        def capture(url, payload, timeout, api_key=""):
            seen["key"] = api_key
            return reply("ask_user")
        os.environ["D1_TEST_TOKEN"] = "tok-123"
        try:
            hook = router_hook.RouterHook(get_config=config(router_api_key_env="D1_TEST_TOKEN"), poster=capture)
            hook.hint_for("x")
        finally:
            os.environ.pop("D1_TEST_TOKEN", None)
        self.assertEqual(seen["key"], "tok-123")

    def test_missing_env_var_yields_no_token(self):
        seen = {}

        def capture(url, payload, timeout, api_key=""):
            seen["key"] = api_key
            return reply("ask_user")
        hook = router_hook.RouterHook(get_config=config(router_api_key_env="NO_SUCH_VAR_X"), poster=capture)
        hook.hint_for("x")
        self.assertEqual(seen["key"], "")

    def test_timeout_setting_is_passed_through(self):
        seen = {}

        def capture(url, payload, timeout, api_key=""):
            seen["timeout"] = timeout
            return reply("ask_user")
        hook = router_hook.RouterHook(get_config=config(router_timeout_s=3.5), poster=capture)
        hook.hint_for("x")
        self.assertEqual(seen["timeout"], 3.5)


class HookTests(unittest.TestCase):
    def build(self, **settings):
        payload_settings = {"router_enabled": True, **settings}
        return router_hook.RouterHook(
            get_config=config(**payload_settings),
            poster=lambda url, payload, timeout, api_key='': reply("delegate_parallel", {"delegate_parallel": 0.9}),
        )

    def test_returns_context_for_the_delegate_class(self):
        result = self.build().on_pre_llm_call(session_id="s1", user_message="2つに分けて並列で")
        self.assertIn("delegate_task", result["context"])

    def test_disabled_hook_never_calls_the_router(self):
        called = []
        hook = router_hook.RouterHook(get_config=config(router_enabled=False),
                                      poster=lambda *a, **k: called.append(1))
        self.assertIsNone(hook.on_pre_llm_call(session_id="s1", user_message="2つに分けて"))
        self.assertEqual(called, [])

    def test_the_same_message_in_a_later_turn_is_routed_again(self):
        # Measured 2026-11-30: keyed by the message alone, the second turn got no router
        # call and no hint. The dedupe exists for a message that reaches the hook twice
        # within one turn, so the turn has to be part of the key.
        calls = []
        hook = router_hook.RouterHook(
            get_config=config(router_enabled=True),
            poster=lambda url, payload, timeout, api_key="": (
                calls.append(payload["state"]) or reply("delegate_parallel", {"delegate_parallel": 0.9})))
        message = "テストと README を2つに分けて並列で"
        self.assertIsNotNone(hook.on_pre_llm_call(session_id="s1", turn_id="t1", user_message=message))
        self.assertIsNotNone(hook.on_pre_llm_call(session_id="s1", turn_id="t2", user_message=message))
        self.assertEqual(len(calls), 2)

    def test_the_same_message_is_not_injected_twice_in_one_session(self):
        hook = self.build()
        self.assertIsNotNone(hook.on_pre_llm_call(session_id="s1", user_message="2つに分けて"))
        self.assertIsNone(hook.on_pre_llm_call(session_id="s1", user_message="2つに分けて"))

    def test_a_different_message_gets_its_own_injection(self):
        hook = self.build()
        self.assertIsNotNone(hook.on_pre_llm_call(session_id="s1", user_message="2つに分けて"))
        self.assertIsNotNone(hook.on_pre_llm_call(session_id="s1", user_message="3つに分けて"))

    def test_non_string_message_is_ignored(self):
        self.assertIsNone(self.build().on_pre_llm_call(session_id="s1", user_message=None))

    def test_missing_kwargs_do_not_raise(self):
        self.assertIsNone(self.build().on_pre_llm_call())


class ContextTests(unittest.TestCase):
    """The previous exchange is added to the state, and only the previous one.

    The measurement behind it (2026-11-29, 10 elliptical follow-ups): the message alone
    put every true split at p=0.41-0.63, under the 0.7 gate; with the previous exchange
    4/5 cleared it. Two extra unrelated exchanges dropped that back to 3/5, so more
    history is not an option.
    """

    HISTORY = [
        {"role": "user", "content": "リリース前チェックの残りは、テスト実行と README の差分確認。"},
        {"role": "assistant", "content": "一覧にしました。"},
    ]

    def test_the_previous_user_and_assistant_turn_become_two_lines(self):
        excerpt = router_hook.context_excerpt(self.HISTORY, "じゃあ並列で")
        self.assertIn("ユーザー: リリース前チェック", excerpt)
        self.assertIn("アシスタント: 一覧に", excerpt)
        self.assertLess(excerpt.index("ユーザー"), excerpt.index("アシスタント"))

    def test_the_current_message_is_not_taken_as_context(self):
        history = self.HISTORY + [{"role": "user", "content": "じゃあ並列で"}]
        self.assertNotIn("じゃあ並列で", router_hook.context_excerpt(history, "じゃあ並列で"))

    def test_a_repeated_request_keeps_the_previous_occurrence_as_context(self):
        history = [
            {"role": "user", "content": [{"type": "text", "text": "画像の比較"},
                                              {"type": "image_url", "image_url": {"url": "x"}}]},
            {"role": "assistant", "content": "前回は画像の違いを確認しました。"},
            {"role": "user", "content": "この続き"},
        ]
        excerpt = router_hook.context_excerpt(history, "この続き")
        self.assertIn("画像の比較", excerpt)

    def test_a_previous_request_matching_the_current_text_is_kept(self):
        history = [
            {"role": "user", "content": "同じ依頼"},
            {"role": "assistant", "content": "前回の回答です"},
        ]
        excerpt = router_hook.context_excerpt(history, "同じ依頼")
        self.assertIn("ユーザー: 同じ依頼", excerpt)
        self.assertIn("アシスタント: 前回の回答です", excerpt)

    def test_the_current_user_row_is_dropped_when_the_hook_message_is_clean_override(self):
        history = self.HISTORY + [{"role": "user", "content": "[音声入力] 同じ依頼"}]
        excerpt = router_hook.context_excerpt(history, "同じ依頼")
        self.assertNotIn("音声入力", excerpt)
        self.assertNotIn("同じ依頼", excerpt)
        self.assertIn("リリース前チェック", excerpt)
        self.assertIn("一覧にしました", excerpt)

    def test_only_the_last_pair_is_kept(self):
        history = [
            {"role": "user", "content": "古い話1"},
            {"role": "assistant", "content": "古い返事1"},
            {"role": "user", "content": "新しい話"},
            {"role": "assistant", "content": "新しい返事"},
        ]
        excerpt = router_hook.context_excerpt(history, "続き")
        self.assertIn("新しい話", excerpt)
        self.assertNotIn("古い話1", excerpt)

    def test_each_half_is_capped(self):
        history = [{"role": "user", "content": "あ" * 900},
                   {"role": "assistant", "content": "い" * 900}]
        excerpt = router_hook.context_excerpt(history, "続き", max_chars=20)
        self.assertLess(len(excerpt), 100)
        self.assertIn("…", excerpt)

    def test_no_user_turn_means_no_excerpt(self):
        self.assertEqual(router_hook.context_excerpt([{"role": "assistant", "content": "x"}], "y"), "")
        self.assertEqual(router_hook.context_excerpt(None, "y"), "")
        self.assertEqual(router_hook.context_excerpt([{"role": "tool", "content": "x"}], "y"), "")

    def test_multimodal_parts_are_flattened_to_text(self):
        history = [
            {"role": "user", "content": [{"type": "text", "text": "画像の比較"},
                                              {"type": "image_url", "image_url": {"url": "x"}}]},
            {"role": "assistant", "content": "前回は画像の違いを確認しました。"},
            {"role": "user", "content": "この続き"},
        ]
        excerpt = router_hook.context_excerpt(history, "この続き")
        self.assertIn("画像の比較", excerpt)

    def test_state_is_bare_on_a_first_turn(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=True))
        self.assertEqual(hook.state_for("2つに分けて", None), "2つに分けて")
        self.assertEqual(hook.state_for("2つに分けて", []), "2つに分けて")

    def test_state_prefixes_the_previous_exchange_when_there_is_one(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=True))
        state = hook.state_for("じゃあ並列で", self.HISTORY)
        self.assertTrue(state.startswith(router_hook.CONTEXT_HEADER))
        self.assertIn("今回の依頼: じゃあ並列で", state)

    def test_context_can_be_switched_off(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=True, router_context=False))
        self.assertEqual(hook.state_for("じゃあ並列で", self.HISTORY), "じゃあ並列で")

    def test_the_hook_sends_the_state_with_the_previous_exchange(self):
        seen = {}

        def capture(url, payload, timeout, api_key=""):
            seen["state"] = payload["state"]
            return reply("delegate_parallel", {"delegate_parallel": 0.9})

        hook = router_hook.RouterHook(get_config=config(router_enabled=True), poster=capture)
        hook.on_pre_llm_call(session_id="s1", user_message="じゃあ並列で",
                             conversation_history=list(self.HISTORY))
        self.assertIn("リリース前チェック", seen["state"])
        self.assertIn("今回の依頼: じゃあ並列で", seen["state"])

    def test_a_prior_turn_naming_the_tool_still_gets_routed(self):
        history = [{"role": "user", "content": "delegate_task の使い方を見せて"},
                   {"role": "assistant", "content": "こう書きます。"}]
        seen = {}

        def capture(url, payload, timeout, api_key=""):
            seen["state"] = payload["state"]
            return reply("delegate_parallel", {"delegate_parallel": 0.9})

        hook = router_hook.RouterHook(get_config=config(router_enabled=True), poster=capture)
        self.assertIsNotNone(hook.on_pre_llm_call(session_id="s1", user_message="じゃあ、それを2つに分けて",
                                                  conversation_history=history))
        self.assertIn("delegate_task", seen["state"])

    def test_the_current_message_naming_the_tool_is_still_skipped(self):
        called = []
        hook = router_hook.RouterHook(get_config=config(router_enabled=True),
                                      poster=lambda *a, **k: called.append(1))
        self.assertIsNone(hook.on_pre_llm_call(session_id="s1", user_message="delegate_task で2つに",
                                               conversation_history=list(self.HISTORY)))
        self.assertEqual(called, [])


class ContextTriggerTests(unittest.TestCase):
    """Only a short, elliptical request gets the previous exchange.

    Measured 2026-11-29: prepending history to a long self-contained request does
    not change its label, only its confidence (R08 ask_user 0.46 -> 0.89), and an
    earlier Q8 run pushed a genuine split (R03) below the 0.7 gate. The gains
    (0/5 -> 4-5/5 over the gate: 4/5 in the first run, 5/5 in both confirmations on
    2026-11-30, n=10) are all on 7-18 character follow-ups.
    """

    HISTORY = ContextTests.HISTORY

    def test_a_long_request_is_classified_alone(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=True))
        message = "このリポジトリの HTTP クライアントを特定して、外部エンドポイントも列挙して。"
        self.assertGreater(len(message), router_hook.CONTEXT_TRIGGER_CHARS)
        self.assertEqual(hook.state_for(message, self.HISTORY), message)

    def test_a_short_request_gets_the_previous_exchange(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=True))
        state = hook.state_for("じゃあ、それで。", self.HISTORY)
        self.assertTrue(state.startswith(router_hook.CONTEXT_HEADER))

    def test_the_boundary_is_the_configured_length(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=True,
                                                        router_context_trigger_chars=10))
        self.assertIn(router_hook.CONTEXT_ASK, hook.state_for("あ" * 10, self.HISTORY))
        self.assertEqual(hook.state_for("あ" * 11, self.HISTORY), "あ" * 11)

    def test_zero_means_always_prepend(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=True,
                                                        router_context_trigger_chars=0))
        self.assertIn(router_hook.CONTEXT_ASK, hook.state_for("あ" * 400, self.HISTORY))

    def test_a_bad_trigger_value_falls_back_to_the_default(self):
        for value in ("x", -3, True, None):
            hook = router_hook.RouterHook(get_config=config(router_enabled=True,
                                                            router_context_trigger_chars=value))
            self.assertEqual(hook.context_trigger_chars(), router_hook.CONTEXT_TRIGGER_CHARS, value)

    def test_a_boolean_context_chars_falls_back_to_the_default(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=True,
                                                        router_context_chars=True))
        self.assertEqual(hook.context_chars(), router_hook.CONTEXT_CHARS)

    def test_the_gate_does_not_check_whitespace_padding(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=True,
                                                        router_context_trigger_chars=5))
        self.assertIn(router_hook.CONTEXT_ASK, hook.state_for("  あああ  ", self.HISTORY))


def _load_plugin_module():
    """Load the package's __init__.py as a plain module (the dir name has a hyphen)."""
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "__init__.py"
    spec = importlib.util.spec_from_file_location("tool_routing_plugin_init", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PackageRegistrationTests(unittest.TestCase):
    """The section and the router hooks are independent.

    The hint names core's ``delegate_task`` and the guard only needs core's
    ``delegate_task``/``clarify``, so a disabled section (or an unreadable default)
    must not disable the router.
    """

    class Ctx:
        def __init__(self, enabled=True):
            self.settings = {"enabled": enabled, "router_enabled": True, "router_url": "http://x",
                             "router_model": "m", "router_threshold": 0.7,
                             "router_api_key_env": "", "router_api_key_file": ""}
            self.calls = []

        def get_config(self, key, default=None):
            return self.settings.get(key, default)

        def register_system_prompt_section(self, *args, **kwargs):
            self.calls.append(("section", args[0]))

        def register_hook(self, name, callback, **kwargs):
            self.calls.append(("hook", name))

    def test_both_hooks_are_registered_and_no_tool_is(self):
        ctx = self.Ctx()
        _load_plugin_module().register(ctx)
        self.assertNotIn(("tool", "delegate_parallel"), ctx.calls)
        self.assertIn(("hook", "pre_llm_call"), ctx.calls)
        self.assertIn(("hook", "pre_tool_call"), ctx.calls)

    def test_the_section_still_registers_first(self):
        ctx = self.Ctx()
        _load_plugin_module().register(ctx)
        self.assertEqual(ctx.calls[0], ("section", "tool-routing.routing-rules"))

    def test_disabling_the_section_keeps_both_hooks(self):
        ctx = self.Ctx(enabled=False)
        _load_plugin_module().register(ctx)
        self.assertNotIn(("section", "tool-routing.routing-rules"), ctx.calls)
        self.assertIn(("hook", "pre_llm_call"), ctx.calls)
        self.assertIn(("hook", "pre_tool_call"), ctx.calls)


class HintTemplateTests(unittest.TestCase):
    def test_a_broken_template_injects_nothing_instead_of_raising(self):
        hook = router_hook.RouterHook(
            get_config=config(router_enabled=True),
            poster=lambda url, payload, timeout, api_key="": reply(
                "delegate_parallel", {"delegate_parallel": 0.9}))
        original = router_hook.HINT
        router_hook.HINT = "bad {placeholder} {prob:.2f}"
        try:
            self.assertIsNone(hook.hint_for("2つに分けて並列で"))
        finally:
            router_hook.HINT = original


class GateSettingValidationTests(unittest.TestCase):
    """The threshold and timeout are settings, so they need the same scrutiny as the reply."""

    def hook(self, **settings):
        return router_hook.RouterHook(
            get_config=lambda key, default=None: settings.get(key, default),
            poster=lambda url, payload, timeout, api_key="": {})

    def test_a_nan_threshold_falls_back_to_the_default(self):
        self.assertEqual(self.hook(router_threshold=float("nan")).threshold(),
                         router_hook.DEFAULT_THRESHOLD)

    def test_out_of_range_thresholds_fall_back_to_the_default(self):
        for value in (float("inf"), 2.0, 0.0, -1.0):
            self.assertEqual(self.hook(router_threshold=value).threshold(),
                             router_hook.DEFAULT_THRESHOLD, value)

    def test_a_usable_threshold_is_kept(self):
        self.assertEqual(self.hook(router_threshold=0.9).threshold(), 0.9)
        self.assertEqual(self.hook(router_threshold=1.0).threshold(), 1.0)

    def test_boolean_values_are_not_numbers(self):
        self.assertEqual(self.hook(router_threshold=True).threshold(),
                         router_hook.DEFAULT_THRESHOLD)
        self.assertEqual(self.hook(router_threshold=False).threshold(),
                         router_hook.DEFAULT_THRESHOLD)
        self.assertEqual(self.hook(router_timeout_s=True).timeout(),
                         router_hook.DEFAULT_TIMEOUT_S)

    def test_a_nan_threshold_does_not_inject_a_zero_probability(self):
        hook = router_hook.RouterHook(
            get_config=lambda key, default=None: {"enabled": True, "router_enabled": True,
                                                  "router_url": "http://x",
                                                  "router_threshold": float("nan"),
                                                  "router_api_key_env": "",
                                                  "router_api_key_file": ""}.get(key, default),
            poster=lambda url, payload, timeout, api_key="": {"answers": {"action": {
                "choice": "delegate_parallel", "probabilities": {"delegate_parallel": 0.0}}}})
        self.assertIsNone(hook.hint_for("テストと README を2つに分けて並列で"))

    def test_timeouts_are_finite_positive_and_capped(self):
        self.assertEqual(self.hook(router_timeout_s=float("nan")).timeout(),
                         router_hook.DEFAULT_TIMEOUT_S)
        self.assertEqual(self.hook(router_timeout_s=float("inf")).timeout(),
                         router_hook.DEFAULT_TIMEOUT_S)
        self.assertEqual(self.hook(router_timeout_s=-1).timeout(), router_hook.DEFAULT_TIMEOUT_S)
        self.assertEqual(self.hook(router_timeout_s=5).timeout(), 5)
        self.assertEqual(self.hook(router_timeout_s=1e9).timeout(), router_hook.MAX_TIMEOUT_S)


class ProbabilityValidationTests(unittest.TestCase):
    """A local model may answer NaN / Infinity / 1.5; none of those is a probability."""

    def hint_for(self, value):
        # Pin the threshold: this fixture tests the boundaries at 0.7, not the helper's default.
        hook = router_hook.RouterHook(
            get_config=config(router_enabled=True, router_threshold=0.7),
            poster=lambda url, payload, timeout, api_key="": {
                "answers": {"action": {"choice": "delegate_parallel",
                                       "probabilities": {"delegate_parallel": value}}}})
        return hook.hint_for("テストと README を2つに分けて並列で")

    def test_a_boolean_is_not_a_probability(self):
        # float(True) == 1.0, so an unguarded cast turns {"delegate_parallel": true} into
        # a full-confidence vote.
        self.assertIsNone(self.hint_for(True))
        self.assertIsNone(self.hint_for(False))

    def test_a_string_is_not_a_probability(self):
        self.assertIsNone(self.hint_for("0.9"))

    def test_integers_are_still_numbers(self):
        self.assertIsNotNone(self.hint_for(1))

    def test_abnormal_values_are_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf"), 1.5, -0.2):
            self.assertIsNone(self.hint_for(value), value)

    def test_the_boundaries_still_work(self):
        self.assertIsNotNone(self.hint_for(0.7))
        self.assertIsNotNone(self.hint_for(1.0))
        self.assertIsNone(self.hint_for(0.69))
        self.assertIsNone(self.hint_for(0.0))


class ApiKeyTests(unittest.TestCase):
    def test_env_var_wins_over_the_file(self):
        import os, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as handle:
            handle.write("LM_API_KEY=from-file\n")
            path = handle.name
        os.environ["D1_KEY_TEST"] = "from-env"
        try:
            hook = router_hook.RouterHook(get_config=config(
                router_api_key_env="D1_KEY_TEST", router_api_key_file=path))
            self.assertEqual(hook.api_key(), "from-env")
        finally:
            os.environ.pop("D1_KEY_TEST", None)
            os.unlink(path)

    def test_file_fallback_accepts_export_and_quotes(self):
        import tempfile, os
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as handle:
            handle.write('# comment\nexport OTHER=x\nexport D1_KEY_TEST2="tok"\n')
            path = handle.name
        try:
            hook = router_hook.RouterHook(get_config=config(
                router_api_key_env="D1_KEY_TEST2", router_api_key_file=path))
            self.assertEqual(hook.api_key(), "tok")
        finally:
            os.unlink(path)


class RegisterTests(unittest.TestCase):
    def test_registers_the_pre_llm_call_hook(self):
        calls = []

        class Ctx:
            def get_config(self, key, default=None):
                return default

            def register_hook(self, name, callback, **kwargs):
                calls.append((name, callback))

        hook = router_hook.register(Ctx())
        self.assertIsNotNone(hook)
        self.assertEqual(calls[0][0], "pre_llm_call")

    def test_host_without_register_hook_is_reported_not_raised(self):
        class Ctx:
            pass
        self.assertIsNone(router_hook.register(Ctx()))




class SplitGuardTests(unittest.TestCase):
    """pre_tool_call: a one-task delegate_task on a split turn is rejected once."""

    def setUp(self):
        self.hook = router_hook.RouterHook(
            get_config=config(router_enabled=True),
            poster=lambda url, payload, timeout, api_key="": reply(
                "delegate_parallel", {"delegate_parallel": 0.9}))
        self.hook.on_pre_llm_call(session_id="s1", task_id="t1", turn_id="t1",
                                  user_message="2つに分けて並列で")

    def call(self, **kwargs):
        payload = {"tool_name": "delegate_task", "session_id": "s1", "task_id": "t1",
                   "turn_id": "t1", "args": {"tasks": [{"goal": "a"}]}}
        payload.update(kwargs)
        return self.hook.on_pre_tool_call(**payload)

    def test_one_task_is_blocked_with_a_split_instruction(self):
        verdict = self.call()
        self.assertEqual(verdict["action"], "block")
        self.assertIn("two", verdict["message"])
        self.assertIn("delegate_task", verdict["message"])

    def test_the_block_names_the_shape_the_model_sent(self):
        # Measured 2026-12-07: three identical 1-task calls survived a shape-agnostic message,
        # so the message must say what it actually received.
        verdict = self.call()
        self.assertIn("you sent 1 task", verdict["message"])
        self.assertTrue(verdict["message"].startswith("Rejected: you sent 1 task"))

    def test_a_string_encoded_tasks_array_is_named(self):
        verdict = self.call(args={"tasks": '[{"goal": "a"}, {"goal": "b"}]'})
        self.assertIn("you sent `tasks` as str", verdict["message"])

    def test_a_missing_tasks_array_is_named(self):
        self.assertIn("you sent no `tasks` array", self.call(args={})["message"])

    def test_the_retry_with_two_tasks_passes(self):
        self.call()
        self.assertIsNone(self.call(args={"tasks": [{"goal": "a"}, {"goal": "b"}]}))

    def test_three_real_tasks_pass(self):
        # A request that names three subtasks (bench item R05: one article per agent)
        # must not be blocked — forcing it to two silently drops one.
        hook = router_hook.RouterHook(
            get_config=config(router_enabled=True),
            poster=lambda url, payload, timeout, api_key="": reply(
                "delegate_parallel", {"delegate_parallel": 0.9}))
        hook.on_pre_llm_call(session_id="s3", task_id="t3", turn_id="t3",
                             user_message="3本の記事を1本ずつ別のエージェントに要約させて")
        verdict = hook.on_pre_tool_call(
            tool_name="delegate_task", session_id="s3", task_id="t3", turn_id="t3",
            args={"tasks": [{"goal": "article one"}, {"goal": "article two"},
                            {"goal": "article three"}]})
        self.assertIsNone(verdict)

    def test_a_third_task_for_a_two_item_request_is_blocked(self):
        # The live buddy run (2026-12-08) sent 3 tasks for a 2-item request; the third
        # goal was a natural-language placeholder. The named count now catches it.
        verdict = self.call(args={"tasks": [{"goal": "a"}, {"goal": "b"}, {"goal": "c"}]})
        self.assertEqual(verdict["action"], "block")
        self.assertIn("you sent 3 tasks but the request names 2 work items", verdict["message"])
        self.assertIn("final summary", verdict["message"])

    def test_an_english_digit_count_is_enforced_too(self):
        # Review finding 2026-12-08: "Split into 2 tasks" parsed as None, so a 3-task
        # call on it passed the over-split check.
        hook = router_hook.RouterHook(
            get_config=config(router_enabled=True),
            poster=lambda url, payload, timeout, api_key="": reply(
                "delegate_parallel", {"delegate_parallel": 0.9}))
        hook.on_pre_llm_call(session_id="s5", task_id="t5", turn_id="t5",
                             user_message="Split into 2 tasks and run them in parallel")
        verdict = hook.on_pre_tool_call(
            tool_name="delegate_task", session_id="s5", task_id="t5", turn_id="t5",
            args={"tasks": [{"goal": "a"}, {"goal": "b"}, {"goal": "c"}]})
        self.assertEqual(verdict["action"], "block")
        self.assertIn("you sent 3 tasks but the request names 2 work items", verdict["message"])
        self.assertIsNone(hook.on_pre_tool_call(
            tool_name="delegate_task", session_id="s5", task_id="t5", turn_id="t5",
            args={"tasks": [{"goal": "a"}, {"goal": "b"}]}))

    def test_a_filler_entry_is_blocked_and_the_real_retry_passes(self):
        # Measured 2026-12-06: the model split correctly, then padded the array with a
        # third task whose goal was the literal word "dummy" (and once "unused").
        for filler in ("dummy", "unused"):
            fresh = router_hook.RouterHook(
                get_config=config(router_enabled=True),
                poster=lambda url, payload, timeout, api_key="": reply(
                    "delegate_parallel", {"delegate_parallel": 0.9}))
            fresh.on_pre_llm_call(session_id="s1", task_id="t1", turn_id="t1",
                                  user_message="3つに分けて並列で")
            verdict = fresh.on_pre_tool_call(tool_name="delegate_task", session_id="s1",
                                            task_id="t1", turn_id="t1",
                                            args={"tasks": [{"goal": "a"}, {"goal": "b"},
                                                            {"goal": filler}]})
            self.assertEqual(verdict["action"], "block", filler)
            self.assertIn("filler", verdict["message"])
            self.assertIsNone(fresh.on_pre_tool_call(tool_name="delegate_task", session_id="s1",
                                                    task_id="t1", turn_id="t1",
                                                    args={"tasks": [{"goal": "a"}, {"goal": "b"}]}))

    def test_a_task_that_is_not_a_goal_mapping_is_blocked(self):
        # Review finding 2026-12-06: bare strings, or objects without a "goal", clear a
        # guard that only inspects Mapping goals — but the tool cannot run them.
        for tasks in (["a", "b"], [{"goal": "a"}, {"foo": 1}], [{"goal": "a"}, {"goal": 12}]):
            fresh = router_hook.RouterHook(
                get_config=config(router_enabled=True),
                poster=lambda url, payload, timeout, api_key="": reply(
                    "delegate_parallel", {"delegate_parallel": 0.9}))
            fresh.on_pre_llm_call(session_id="s1", task_id="t1", turn_id="t1",
                                  user_message="2つに分けて並列で")
            verdict = fresh.on_pre_tool_call(tool_name="delegate_task", session_id="s1",
                                            task_id="t1", turn_id="t1", args={"tasks": tasks})
            self.assertEqual(verdict["action"], "block", tasks)

    def test_the_tools_own_placeholder_patterns_are_blocked_here_first(self):
        # Mirrors tools/delegate_tool_tasks.py (#81141): the tool refuses these too, but the
        # guard's message carries the shape, so blocking here is a better round trip.
        # "dummy." is here because the re-review caught the denylist losing its punctuation
        # strip when the patterns were added.
        for goal in ("task 1", "task 1。", "task 1.", "TODO", "TODO。", "<feature_name>", "dummy.", "unused:"):
            fresh = router_hook.RouterHook(
                get_config=config(router_enabled=True),
                poster=lambda url, payload, timeout, api_key="": reply(
                    "delegate_parallel", {"delegate_parallel": 0.9}))
            fresh.on_pre_llm_call(session_id="s1", task_id="t1", turn_id="t1",
                                  user_message="2つに分けて並列で")
            verdict = fresh.on_pre_tool_call(
                tool_name="delegate_task", session_id="s1", task_id="t1", turn_id="t1",
                args={"tasks": [{"goal": "run the test suite"}, {"goal": goal}]})
            self.assertEqual(verdict["action"], "block", goal)

    def test_a_string_encoded_array_is_blocked_and_the_shape_is_shown(self):
        verdict = self.call(args={"tasks": '[{"goal": "a"}, {"goal": "b"}]'})
        self.assertEqual(verdict["action"], "block")
        self.assertIn('"tasks": [{', verdict["message"])

    def test_blocks_stop_after_the_limit_so_nothing_loops(self):
        for _ in range(router_hook.SPLIT_BLOCK_LIMIT):
            self.assertIsNotNone(self.call())
        self.assertIsNone(self.call())

    def test_a_turn_the_router_did_not_flag_is_left_alone(self):
        self.assertIsNone(self.call(turn_id="other", task_id="other"))

    def test_the_flag_expires_with_the_turn(self):
        # A split turn must not keep refusing a legitimate one-task delegation later
        # in the same session (measured 2026-11-29: it did, until the flag was scoped
        # to (session_id, turn_id)).
        self.assertIsNotNone(self.call(turn_id="t1"))
        self.assertIsNone(self.call(turn_id="t2", args={"tasks": [{"goal": "one"}]}))

    def test_other_tools_are_left_alone(self):
        self.assertIsNone(self.call(tool_name="kanban_create"))

    def test_nothing_happens_when_the_router_is_off(self):
        hook = router_hook.RouterHook(get_config=config(router_enabled=False))
        self.assertIsNone(hook.on_pre_tool_call(tool_name="delegate_task", session_id="s",
                                                task_id="t", args={"tasks": [{"goal": "a"}]}))

class StateCapTests(unittest.TestCase):
    """A new session must not wipe the in-flight guard state of older sessions."""

    def _hook(self):
        return router_hook.RouterHook(
            get_config=config(router_enabled=True),
            poster=lambda url, payload, timeout, api_key="": reply(
                "delegate_parallel", {"delegate_parallel": 0.9}))

    def test_65_sessions_do_not_wipe_an_active_guard(self):
        hook = self._hook()
        for i in range(1, 66):
            hook.on_pre_llm_call(session_id=f"s{i}", turn_id=f"t{i}",
                                 user_message=f"2つに分けて並列で {i}")
        self.assertIn("s1", hook._forced)
        self.assertIn("s1", hook._request_count)
        verdict = hook.on_pre_tool_call(
            tool_name="delegate_task", session_id="s1", turn_id="t1",
            args={"tasks": [{"goal": "a"}]})
        self.assertEqual(verdict["action"], "block")

    def test_the_cap_evicts_only_the_oldest_entry(self):
        hook = self._hook()
        for i in range(1, router_hook.STATE_LIMIT + 2):
            hook.on_pre_llm_call(session_id=f"s{i}", turn_id=f"t{i}",
                                 user_message=f"2つに分けて並列で {i}")
        self.assertEqual(len(hook._forced), router_hook.STATE_LIMIT)
        self.assertNotIn("s1", hook._forced)
        self.assertIn(f"s{router_hook.STATE_LIMIT + 1}", hook._forced)
        self.assertEqual(len(hook._request_count), router_hook.STATE_LIMIT)


class AskGuardTests(unittest.TestCase):
    """pre_tool_call: a split turn that ends in `clarify` is redirected once.

    Measured 2026-12-07 (agent2 battery, IQ2_M): the A3 request ("2つの子エージェントに
    分けて並列で走らせて") is answered with `clarify` 0/5, while the same model builds a
    correct two-task call when the tool is named (A3b 5/5). The guard keys off the router's
    own per-turn verdict, so it cannot touch the ask_user class.
    """

    def setUp(self):
        self.hook = router_hook.RouterHook(
            get_config=config(router_enabled=True),
            poster=lambda url, payload, timeout, api_key="": reply(
                "delegate_parallel", {"delegate_parallel": 0.9}))
        self.hook.on_pre_llm_call(session_id="s1", task_id="t1", turn_id="t1",
                                  user_message="2つに分けて並列で")

    def ask(self, **kwargs):
        payload = {"tool_name": "clarify", "session_id": "s1", "task_id": "t1",
                   "turn_id": "t1", "args": {"question": "どちらから?"}}
        payload.update(kwargs)
        return self.hook.on_pre_tool_call(**payload)

    def test_clarify_on_a_split_turn_is_blocked_with_a_delegate_instruction(self):
        verdict = self.ask()
        self.assertEqual(verdict["action"], "block")
        self.assertIn("delegate_task", verdict["message"])
        self.assertIn("one entry per item", verdict["message"])
        self.assertNotIn("dummy", verdict["message"])

    def test_the_ask_block_is_not_hardcoded_to_two(self):
        # The router's delegate_parallel class also covers a three-way split (R05);
        # the message must name the items the request names, not "those two".
        verdict = self.ask()
        self.assertNotIn("two", verdict["message"].lower())
        self.assertIn("every result", verdict["message"])

    def test_a_second_clarify_is_let_through(self):
        self.ask()
        self.assertIsNone(self.ask())

    def test_clarify_without_a_split_verdict_passes(self):
        fresh = router_hook.RouterHook(
            get_config=config(router_enabled=True),
            poster=lambda url, payload, timeout, api_key="": reply(
                "ask_user", {"ask_user": 0.9}))
        fresh.on_pre_llm_call(session_id="s2", task_id="t2", turn_id="t2",
                              user_message="どっちのブランチで作業する?")
        self.assertIsNone(fresh.on_pre_tool_call(
            tool_name="clarify", session_id="s2", task_id="t2", turn_id="t2",
            args={"question": "?"}))

    def test_clarify_on_a_later_turn_passes(self):
        self.assertIsNone(self.ask(turn_id="t9", task_id="t9"))

    def test_router_disabled_never_blocks_clarify(self):
        off = router_hook.RouterHook(get_config=config(router_enabled=False))
        self.assertIsNone(off.on_pre_tool_call(
            tool_name="clarify", session_id="s3", task_id="t3", turn_id="t3", args={}))

    def test_ask_guard_off_lets_the_question_through(self):
        off = router_hook.RouterHook(
            get_config=config(router_enabled=True, ask_guard=False),
            poster=lambda url, payload, timeout, api_key="": reply(
                "delegate_parallel", {"delegate_parallel": 0.9}))
        off.on_pre_llm_call(session_id="s4", task_id="t4", turn_id="t4",
                            user_message="2つに分けて並列で")
        self.assertIsNone(off.on_pre_tool_call(
            tool_name="clarify", session_id="s4", task_id="t4", turn_id="t4", args={}))

    def test_a_delegate_task_is_still_judged_by_the_shape_guard(self):
        # The clarify branch must not swallow the existing guard.
        verdict = self.hook.on_pre_tool_call(
            tool_name="delegate_task", session_id="s1", task_id="t1", turn_id="t1",
            args={"tasks": [{"goal": "a"}]})
        self.assertEqual(verdict["action"], "block")
        self.assertIn("two", verdict["message"])


class MachineMessageTests(unittest.TestCase):
    """A generated row is not a request; classifying it only risks a wrong hint.

    Measured on the live profile 2026-12-08: of 1,385 user-role rows, 369 start with one
    of these markers (CONTEXT: 254, [Discussion: 53, [kanban] 31, # Kanban task 18,
    [ASYNC DELEGATION 11, [Group chat: 2), and 37 of the 45 distinct split-shaped
    messages in 100 days were machine-generated — the kanban titles alone scored
    p=.52-.63, i.e. one step below the gate that injects.
    """

    SAMPLES = (
        "CONTEXT: ワークスペース: /tmp/a3-smoke make test の結果は…",
        '[Discussion: "Assistant, Buddy"] You are @buddy, one participant…',
        "[kanban] Task t_8d560f91 completed. Title: テスト実行: make test を並列で",
        "# Kanban task t_12945758: テスト実行: make test を走らせる",
        "[ASYNC DELEGATION BATCH COMPLETE — deleg_066ae8aa] A background fan-out unit…",
        '[Group chat: "research"] 2つに分けて並列で集めて。',
    )

    @staticmethod
    def _hook(**settings):
        called = []

        def poster(url, payload, timeout, api_key=""):
            called.append(payload)
            return reply("delegate_parallel", {"delegate_parallel": 0.9})

        settings.setdefault("router_enabled", True)
        return router_hook.RouterHook(get_config=config(**settings), poster=poster), called

    def test_each_generated_marker_is_left_unclassified(self):
        for sample in self.SAMPLES:
            hook, called = self._hook()
            self.assertIsNone(hook.on_pre_llm_call(session_id="s1", user_message=sample), sample)
            self.assertEqual(called, [], sample)

    def test_a_request_that_merely_mentions_the_words_is_still_classified(self):
        # The inverse guard: the marker must be at the line start. A request that talks
        # about kanban, CONTEXT or Discussion is the user's own words.
        for sample in ("kanban の通知を止めたい。やり方を教えて",
                       "この CONTEXT という語の意味を説明して",
                       "Discussion の議題を2つに分けて整理して"):
            hook, called = self._hook()
            self.assertIsNotNone(hook.on_pre_llm_call(session_id="s1", user_message=sample), sample)
            self.assertEqual(len(called), 1, sample)

    def test_the_skip_can_be_turned_off(self):
        hook, called = self._hook(skip_machine_messages=False)
        self.assertIsNotNone(hook.on_pre_llm_call(
            session_id="s1", user_message="CONTEXT: 2つに分けて並列で"))
        self.assertEqual(len(called), 1)

    def test_a_generated_row_in_the_history_does_not_mute_the_current_request(self):
        # The predicate is the routing target, not the enriched state: a kanban title in
        # the previous exchange must not stop a real follow-up from being classified.
        hook, called = self._hook(router_context_trigger_chars=0)
        history = [{"role": "user", "content": "[kanban] Task t_x completed. Title: 並列で"},
                   {"role": "assistant", "content": "完了しました。"}]
        hint = hook.on_pre_llm_call(session_id="s1", user_message="じゃあ、その2つを並列で回して。",
                                    conversation_history=history)
        self.assertIsNotNone(hint)
        self.assertEqual(len(called), 1)
        self.assertIn("[kanban]", called[0]["state"])

    def test_non_string_payloads_are_not_mistaken_for_markers(self):
        self.assertFalse(router_hook.is_machine_message(None))
        self.assertFalse(router_hook.is_machine_message(7))
        self.assertFalse(router_hook.is_machine_message(
            [{"type": "text", "text": "CONTEXT: x"}]))
        self.assertTrue(router_hook.is_machine_message("  \n[kanban] done"))


class NestedTurnTests(unittest.TestCase):
    """A child at the leaf depth cannot delegate, so it must not be told to.

    Core defaults to ``delegation.max_spawn_depth = 1`` (flat: parent 0 -> child 1, the
    child is a leaf; ``agent/subagents/config.py``). Measured on the live profile
    2026-12-08: 287 of 1,385 user rows arrived from child sessions, 6 of 104 injections
    were child turns, and children made 0 delegate_task calls with 0 guard refusals —
    those 6 hints named a tool the child could not call.

    The signal is ``platform == "subagent"`` (``agent/subagents/spawn.py:319``), NOT
    ``parent_session_id``: core also stamps a parent on resume and branch
    (``hermes_cli/cli_commands_mixin.py:698,782``), so keying on it would silence every
    resumed conversation. That inverse case is pinned below.
    """

    def hook(self, depth=1, **settings):
        called = []

        def poster(url, payload, timeout, api_key=""):
            called.append(payload)
            return reply("delegate_parallel", {"delegate_parallel": 0.9})

        def loader():
            if isinstance(depth, Exception):
                raise depth
            return depth

        settings.setdefault("router_enabled", True)
        return (router_hook.RouterHook(get_config=config(**settings), poster=poster,
                                       max_depth_loader=loader), called)

    def test_a_leaf_child_turn_is_not_classified(self):
        hook, called = self.hook(depth=1)
        self.assertIsNone(hook.on_pre_llm_call(
            session_id="s1", user_message="2つに分けて並列で", platform="subagent"))
        self.assertEqual(called, [])

    def test_a_child_turn_is_classified_when_core_allows_nested_spawning(self):
        hook, called = self.hook(depth=2)
        self.assertIsNotNone(hook.on_pre_llm_call(
            session_id="s1", user_message="2つに分けて並列で", platform="subagent"))
        self.assertEqual(len(called), 1)

    def test_a_resumed_main_session_is_still_classified(self):
        # The trap: resume/branch sets parent_session_id on a depth-0 session.
        hook, called = self.hook(depth=1)
        self.assertIsNotNone(hook.on_pre_llm_call(
            session_id="s1", user_message="2つに分けて並列で", platform="cli",
            parent_session_id="old-session-id"))
        self.assertEqual(len(called), 1)

    def test_an_unreadable_depth_keeps_the_previous_behaviour(self):
        hook, called = self.hook(depth=RuntimeError("no config"))
        self.assertIsNotNone(hook.on_pre_llm_call(
            session_id="s1", user_message="2つに分けて並列で", platform="subagent"))
        self.assertEqual(len(called), 1)

    def test_the_skip_can_be_turned_off(self):
        hook, called = self.hook(depth=1, skip_nested_turns=False)
        self.assertIsNotNone(hook.on_pre_llm_call(
            session_id="s1", user_message="2つに分けて並列で", platform="subagent"))
        self.assertEqual(len(called), 1)

    def test_a_skipped_child_turn_never_arms_the_guard(self):
        # No injection means no `_forced`, so a later delegate_task is not judged by the
        # split guard — the behaviour the child already has today (0 refusals).
        hook, _ = self.hook(depth=1)
        hook.on_pre_llm_call(session_id="s1", task_id="t1", turn_id="t1",
                             user_message="2つに分けて並列で", platform="subagent")
        self.assertIsNone(hook.on_pre_tool_call(
            tool_name="delegate_task", session_id="s1", task_id="t1", turn_id="t1",
            args={"tasks": [{"goal": "only one"}]}))


if __name__ == "__main__":
    unittest.main()
