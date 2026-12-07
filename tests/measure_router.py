"""Measure the router on the follow-up set (and optional main/hard-negative sets).

Not a unit test: this talks to a live /v1/systemone endpoint. It exists so the
numbers in the README and plugin.yaml can be reproduced on the same rows, and so a
tuning change can be compared against them instead of a remembered figure.

    # llama-server (no auth, no model id):
    python3 tests/measure_router.py --url http://127.0.0.1:8080/v1/systemone
    # LM Studio (bearer token from $LM_API_KEY, model id required):
    python3 tests/measure_router.py --url http://127.0.0.1:1234/v1/systemone --model d1-3b
    python3 tests/measure_router.py --trigger 0          # the old "always prepend"
    python3 tests/measure_router.py --main .../router-ja-20.json --hardneg .../router-ja-hardneg.json

Main and hard-negative items run as a session: each row sees the rows before it as
history, which is the condition where prepending history moved a split below the
gate. Follow-up items carry their own two-row history in the fixture.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent


def load_plugin():
    spec = importlib.util.spec_from_file_location("router_hook", HERE.parent / "router_hook.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _probability(value: Any) -> float | None:
    """A JSON number in [0, 1], or ``None``; mirrors ``parse_decision``'s checks."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        return None
    return number


def session_history(items: list[dict[str, Any]], index: int) -> list[dict[str, str]]:
    history: list[dict[str, str]] = []
    for item in items[:index]:
        history.append({"role": "user", "content": item["prompt"]})
        history.append({"role": "assistant", "content": "対応しました。"})
    return history


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8080/v1/systemone")
    parser.add_argument("--followup", default=str(HERE / "items" / "router-ja-followup.json"))
    parser.add_argument("--main", default="")
    parser.add_argument("--hardneg", default="")
    # The README's install examples and the v3 calibration use 0.65; keep the
    # measurement tool on that operating point instead of the old 0.7.
    parser.add_argument("--threshold", type=float, default=0.65)
    parser.add_argument("--trigger", type=int, default=None,
                        help="override router_context_trigger_chars (0 = always prepend)")
    parser.add_argument("--timeout", type=float, default=30.0)
    # LM Studio requires a bearer token; llama-server does not. Default to the env var
    # the plugin itself reads so an LM Studio run needs no extra flag.
    parser.add_argument("--api-key", default=os.environ.get("LM_API_KEY", ""),
                        help="bearer token (default: $LM_API_KEY); empty for llama-server")
    parser.add_argument("--model", default="",
                        help="model id for backends that require one (LM Studio: d1-3b)")
    args = parser.parse_args()

    rh = load_plugin()
    settings: dict[str, Any] = {"router_enabled": True}
    if args.trigger is not None:
        settings["router_context_trigger_chars"] = args.trigger
    hook = rh.RouterHook(get_config=lambda key, default=None: settings.get(key, default))

    def rows_for(path: str, *, own_history: bool) -> list[dict[str, Any]]:
        items = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        rows = []
        for index, item in enumerate(items):
            history = item.get("history") if own_history else session_history(items, index)
            state = hook.state_for(item["prompt"], history)
            body = rh.post_json(args.url, rh.build_payload(state, model=args.model),
                                timeout=args.timeout, api_key=args.api_key)
            choice, probability = rh.parse_decision(body)
            node = (body.get("answers") or {}).get("action") if isinstance(body, dict) else None
            probabilities = node.get("probabilities") if isinstance(node, dict) else None
            p_delegate = None
            if isinstance(probabilities, dict):
                p_delegate = _probability(probabilities.get("delegate_parallel"))
            rows.append({"id": item["id"], "gold": item["gold"], "choice": choice,
                         "p": probability, "p_delegate": p_delegate, "state": state})
        return rows

    def report(name: str, rows: list[dict[str, Any]]) -> None:
        gold_del = [r for r in rows if r["gold"] == "delegate_parallel"]
        injected = [r for r in gold_del if r["choice"] == "delegate_parallel"
                    and r["p"] is not None and r["p"] >= args.threshold]
        false_pos = [r for r in rows if r["gold"] != "delegate_parallel"
                     and r["choice"] == "delegate_parallel"
                     and r["p"] is not None and r["p"] >= args.threshold]
        # The README's threshold-sweep table uses the delegate_parallel probability,
        # independent of which label won; keep that stricter count too.
        delegate_fire = [r for r in rows if r["gold"] != "delegate_parallel"
                         and r["p_delegate"] is not None and r["p_delegate"] >= args.threshold]
        correct = sum(1 for r in rows if r["choice"] == r["gold"])
        print(f"\n{name}: {correct}/{len(rows)} labels, delegate injected "
              f"{len(injected)}/{len(gold_del)} at t={args.threshold}, "
              f"delegate-p fire {len(delegate_fire)}, false positives {len(false_pos)}")
        for row in rows:
            mark = "ok" if row["choice"] == row["gold"] else "MISS"
            gate = "INJECT" if row in injected else ""
            probability = "n/a" if row["p"] is None else f"{row['p']:.3f}"
            p_delegate = "n/a" if row["p_delegate"] is None else f"{row['p_delegate']:.3f}"
            print(f"  {row['id']:>4} {row['gold']:<17} -> {row['choice'] or '(none)':<17} "
                  f"p={probability:>5} p_del={p_delegate:>5} {mark:<4} {gate}")
        for row in false_pos:
            print(f"  FALSE POSITIVE {row['id']}: {row['state'][:120]!r}")
        for row in delegate_fire:
            print(f"  DELEGATE-P FIRE {row['id']}: p_del={row['p_delegate']:.3f}")

    report("follow-up", rows_for(args.followup, own_history=True))
    if args.main:
        report("main-20 (session)", rows_for(args.main, own_history=False))
    if args.hardneg:
        report("hard-negative (session)", rows_for(args.hardneg, own_history=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
