"""Live end-to-end check for tool-routing: a real session, a real model, core's own log.

Why the CLI and not an in-process probe: the section is rendered through the plugin
host when the profile sets ``plugins.isolation: host`` (the live profile does), and only the real
CLI entry point wires that host's interpreter — an ad-hoc ``python -c`` import of the
core renders it in a process whose ``sys.path`` the host does not share.

What it proves:
1. ``hermes -p <profile> `` starts a session with the plugin enabled,
2. core logs ``Session plugin prompt section: id=tool-routing.routing-rules`` for
   that very session id — i.e. the section reached the built system prompt.

Run (needs a reachable model for the profile; the turn is trivial):
  ~/.hermes/hermes-agent/venv/bin/python tests/verify_live.py <profile>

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
# `hermes chat -q --oneshot` prints `session_id:` to stderr; the interactive banner
# uses `セッション:` on stdout. The old check read only stdout and only the Japanese
# prefix, so the live check could never see the one-shot exit line.
SESSION_ID_RE = re.compile(r"(?:session_id|セッション):\s+(local-[0-9a-f]+)")
LOG_LINE = f"Session plugin prompt section: id={SECTION_ID}"


def parse_session_id(*streams: str) -> str | None:
    """First ``session_id: local-…`` across the given streams, or ``None``."""
    for text in streams:
        match = SESSION_ID_RE.search(text or "")
        if match:
            return match.group(1)
    return None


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
    session_id = parse_session_id(proc.stderr, proc.stdout)
    if not session_id:
        raise RuntimeError(
            "could not read the session id from the CLI output "
            f"(stdout/stderr tail):\n{(proc.stdout or '')[-400:]}\n{(proc.stderr or '')[-400:]}"
        )
    return session_id


def log_fingerprint(home: Path, session_id: str) -> str | None:
    # The section line is written by the session process, but thread-derived log lines
    # have been seen under the global ~/.hermes/logs path too; check both.
    roots = [home / "logs"]
    global_logs = Path.home() / ".hermes" / "logs"
    if global_logs != home / "logs":
        roots.append(global_logs)
    for root in roots:
        for path in sorted(root.glob("agent.log*")):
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
