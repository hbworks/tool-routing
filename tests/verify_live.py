"""Live end-to-end check for tool-routing: a real session, a real model, core's own log.

Why the CLI and not an in-process probe: the section is rendered through the plugin
host when the profile sets ``plugins.isolation: host`` (buddy does), and only the real
CLI entry point wires that host's interpreter — an ad-hoc ``python -c`` import of the
core renders it in a process whose ``sys.path`` the host does not share.

What it proves:
1. ``hermes -p <profile> `` starts a session with the plugin enabled,
2. core logs ``Session plugin prompt section: id=tool-routing.routing-rules`` for
   that very session id — i.e. the section reached the built system prompt.

Run (needs a reachable model for the profile; the turn is trivial):
  ~/.hermes/hermes-agent/venv/bin/python tests/verify_live.py buddy

Exits non-zero when the section is not in that session's prompt, so a profile where
the plugin is missing, disabled, or erroring never looks green.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

SECTION_ID = "tool-routing.routing-rules"
QUERY = "「確認」とだけ返して"
SESSION_ID_RE = re.compile(r"セッション:\s+(local-[0-9a-f]+)")
LOG_LINE = f"Session plugin prompt section: id={SECTION_ID}"


def profile_home(profile: str) -> Path:
    if profile == "default":
        return Path.home() / ".hermes"
    return Path.home() / ".hermes" / "profiles" / profile


def run_turn(profile: str) -> str:
    proc = subprocess.run(
        ["hermes", "-p", profile, "chat", "-q", QUERY, "--oneshot", "--max-turns", "1"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"hermes chat failed (rc={proc.returncode}): {(proc.stderr or proc.stdout)[-800:]}")
    match = SESSION_ID_RE.search(proc.stdout)
    if not match:
        raise RuntimeError(f"could not read the session id from the CLI output:\n{proc.stdout[-800:]}")
    return match.group(1)


def log_fingerprint(home: Path, session_id: str) -> str | None:
    logs = sorted(home.glob("logs/agent.log*"))
    if not logs:
        return None
    for path in logs:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if LOG_LINE in line and session_id in line:
                        return line.strip()
        except OSError:
            continue
    return None


def main(argv: list[str]) -> int:
    profile = argv[1] if len(argv) > 1 else "assistant"
    home = profile_home(profile)
    print(f"profile: {profile}  home: {home}")
    try:
        session_id = run_turn(profile)
        print(f"session: {session_id}")
        line = log_fingerprint(home, session_id)
    except Exception as exc:
        print(f"RESULT: FAIL — {type(exc).__name__}: {exc}")
        return 1
    if line is None:
        print(f"RESULT: FAIL — no '{LOG_LINE}' line for {session_id} in {home}/logs/agent.log*")
        return 1
    print(f"log: {line}")
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
