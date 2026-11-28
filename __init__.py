"""tool-routing: inject a cache-safe tool-routing rule into every new session."""

import logging

try:
    from .section import POSITION, SECTION_ID, PromptSection
except (ImportError, ValueError):  # loaded as a top-level module (tests, host isolation)
    from section import POSITION, SECTION_ID, PromptSection  # type: ignore

logger = logging.getLogger(__name__)


def register(ctx):
    """Register the system prompt section (cache-safe: rendered once per session)."""
    getter = getattr(ctx, "get_config", None)
    source = PromptSection(get_config=getter if callable(getter) else None)
    if not source.enabled():
        logger.info(
            "tool-routing: disabled by settings "
            "(plugins.entries.tool-routing.settings.enabled=false); no section registered"
        )
        return
    limit = source.max_chars()
    ctx.register_system_prompt_section(SECTION_ID, source.render, position=POSITION, max_chars=limit)
    logger.info(
        "tool-routing: registered system prompt section %s (position=%s, max_chars=%d, default=%d chars)",
        SECTION_ID,
        POSITION,
        limit,
        len(source.default_text()),
    )


__all__ = ["register"]
