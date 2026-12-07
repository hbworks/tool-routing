"""Resolve the text of the ``tool-routing`` system prompt section.

Settings live in ``plugins.entries.tool-routing.settings``:

  ``enabled``    bool  register the section at all (default true)
  ``text``       str   inline override of the built-in rule
  ``text_file``  str   absolute / ``~``-prefixed UTF-8 file, overrides ``text``
  ``max_chars``  int   ceiling for the rendered block (1-4000, default 3000)

Resolution order: ``text_file`` -> ``text`` -> ``default_rules.md``.

Nothing here may raise into the prompt builder: core *skips* a section whose
callable raises (with one warning), which would leave the plugin installed and
silently inert. A broken override therefore degrades to the built-in default and
logs once per reason per process.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)

#: Stable section id. Rendered as ``## Plugin Context: <id>`` in the system prompt,
#: and the key core uses to restore the frozen bytes on resume.
SECTION_ID = "tool-routing.routing-rules"

#: Only placement anchor core supports today.
POSITION = "after_memory"

#: Core's MAX_SYSTEM_PROMPT_SECTION_CHARS; anything larger is dropped, not clipped.
MAX_CHARS_CEILING = 4000

DEFAULT_MAX_CHARS = 3000

DEFAULT_RULES_FILE = Path(__file__).resolve().parent / "default_rules.md"

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}

_WARN_CACHE_LIMIT = 32


def as_bool(value: Any, default: bool) -> bool:
    """Read a config boolean, tolerating the strings a hand-edited config can hold."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUE:
            return True
        if token in _FALSE:
            return False
        return default
    if isinstance(value, int):
        return bool(value)
    return default


def normalize(text: str) -> str:
    """Collapse CRLF/CR and strip the outer whitespace core would render verbatim."""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def clip(text: str, limit: int) -> str:
    """Truncate to ``limit`` characters at a line boundary.

    Core skips an oversized section outright, so clipping here is what keeps a long
    override audible instead of silently disabling the rule.
    """
    if limit <= 0 or len(text) <= limit:
        return text
    head = text[:limit]
    cut = head.rfind("\n")
    if cut > 0:
        head = head[:cut]
    return head.rstrip()


def read_default(path: Optional[Path] = None) -> str:
    """Read the shipped default rule. Raises: a missing default is a broken install."""
    source = DEFAULT_RULES_FILE if path is None else Path(path)
    return normalize(source.read_text(encoding="utf-8"))


def _clean_setting(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


class PromptSection:
    """Turns profile settings into the section's rendered text."""

    def __init__(
        self,
        get_config: Optional[Callable[[str, Any], Any]] = None,
        default_text: Optional[str] = None,
        default_path: Optional[Path] = None,
        warn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._get_config = get_config
        self._default_text = normalize(default_text) if default_text is not None else read_default(default_path)
        self._warn = warn or self._log_warning
        self._warned: dict[str, None] = {}

    # ---------------------------------------------------------------- settings

    def _setting(self, key: str, default: Any = None) -> Any:
        if self._get_config is None:
            return default
        try:
            return self._get_config(key, default)
        except Exception as exc:  # a settings read must never break the section
            self._warn_once(f"config:{key}", "could not read setting %s (%s); using %r" % (key, exc, default))
            return default

    def enabled(self) -> bool:
        return as_bool(self._setting("enabled", True), True)

    def max_chars(self) -> int:
        raw = self._setting("max_chars", DEFAULT_MAX_CHARS)
        if isinstance(raw, bool):  # bool is an int; true must not mean "1 char"
            return DEFAULT_MAX_CHARS
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_MAX_CHARS
        if value <= 0:
            return DEFAULT_MAX_CHARS
        return min(value, MAX_CHARS_CEILING)

    # ----------------------------------------------------------------- content

    def default_text(self) -> str:
        return self._default_text

    def resolve_text(self) -> str:
        """``text_file`` -> ``text`` -> shipped default."""
        inline = _clean_setting(self._setting("text", ""))
        raw_path = _clean_setting(self._setting("text_file", ""))
        if raw_path:
            from_file = self._read_text_file(raw_path)
            if from_file:
                return from_file
        return inline or self._default_text

    def _read_text_file(self, raw_path: str) -> str:
        path = Path(os.path.expandvars(raw_path)).expanduser()
        if not path.is_absolute():
            self._warn_once(
                f"relative:{raw_path}",
                "text_file must be an absolute or ~-prefixed path (%s); using text/default instead" % raw_path,
            )
            return ""
        try:
            text = normalize(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError) as exc:
            self._warn_once(
                f"read:{path}",
                "text_file could not be read (%s): %s; using text/default instead" % (path, exc),
            )
            return ""
        if not text:
            self._warn_once(f"empty:{path}", "text_file is empty (%s); using text/default instead" % path)
        return text

    # ------------------------------------------------------------------ render

    def render(self, session_info: Optional[Mapping[str, Any]] = None) -> str:
        """Section callable handed to core. Never raises."""
        del session_info  # the rules are tool-scoped, not session-scoped
        try:
            text = self.resolve_text()
            limit = self.max_chars()
            clipped = clip(text, limit)
            if clipped != text:
                self._warn_once(
                    "clip:%d" % limit,
                    "section text is longer than max_chars=%d; truncated at a line boundary (%d -> %d chars)"
                    % (limit, len(text), len(clipped)),
                )
            return clipped
        except Exception as exc:  # pragma: no cover - defensive
            self._warn_once(
                "render", "section render failed (%s); falling back to the built-in default" % (exc,)
            )
            # Core skips a section whose text exceeds the registered max_chars, so the
            # fallback must obey the same limit as the normal path, not just the hard
            # 4000-char ceiling.
            safe = clip(self._default_text, self.max_chars())
            return safe

    # ----------------------------------------------------------------- helpers

    def _log_warning(self, text: str) -> None:
        logger.warning("tool-routing: %s", text)

    def _warn_once(self, key: str, text: str) -> None:
        if key in self._warned:
            return
        if len(self._warned) >= _WARN_CACHE_LIMIT:
            self._warned.clear()
        self._warned[key] = None
        try:
            self._warn(text)
        except Exception:
            pass
