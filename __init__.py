"""tool-routing: inject a cache-safe tool-routing rule into every new session."""

import logging

try:
    from . import parallel
    from .section import POSITION, SECTION_ID, PromptSection
except (ImportError, ValueError):  # loaded as a top-level module (tests, host isolation)
    import parallel  # type: ignore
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
    # A schema with two required goals: the one constraint prose could not enforce.
    try:
        ctx.register_tool(
            name="delegate_parallel",
            toolset="tool_routing",
            schema=parallel.SCHEMA,
            handler=lambda args=None, parent_agent=None, **_: parallel.run(args, parent_agent=parent_agent),
        )
        logger.info("tool-routing: registered delegate_parallel (toolset=tool_routing)")
    except Exception as error:  # noqa: BLE001 - never break plugin load over one tool
        logger.warning("tool-routing: could not register delegate_parallel (%s: %s)", type(error).__name__, error)


__all__ = ["register"]
