"""tool-routing: inject a cache-safe tool-routing rule into every new session."""

import logging

try:
    from . import parallel, router_hook
    from .section import POSITION, SECTION_ID, PromptSection
except (ImportError, ValueError):  # loaded as a top-level module (tests, host isolation)
    import parallel  # type: ignore
    import router_hook  # type: ignore
    from section import POSITION, SECTION_ID, PromptSection  # type: ignore

logger = logging.getLogger(__name__)


def register(ctx):
    """Register the system prompt section (cache-safe: rendered once per session)."""
    # Diagnosis line: WARNING survives the session-side log level that swallows this
    # module's INFO. Shows which copy of the plugin the host actually loaded.
    _probe = router_hook.RouterHook(get_config=getattr(ctx, "get_config", None))
    logger.info("tool-routing: loaded %s (router enabled=%s url=%s model=%s threshold=%s key=%s)",
                __file__, _probe.enabled(), _probe.url(), _probe.model(), _probe.threshold(),
                "set" if _probe.api_key() else "MISSING")
    if _probe.enabled() and not _probe.api_key():
        # WARNING, not INFO: a missing token makes every router call 401 and the hook
        # fail open silently. This is the line that would have saved a session.
        logger.warning("tool-routing: router is enabled but no bearer token resolved; "
                       "set plugins.entries.tool-routing.settings.router_api_key_file "
                       "to the profile's .env (the gateway does not inherit it)")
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
            # run_text, not run: the host rejects a dict result for plugin tools.
            handler=lambda args=None, parent_agent=None, **_: parallel.run_text(
                args, parent_agent=parent_agent),
        )
        logger.info("tool-routing: registered delegate_parallel (toolset=tool_routing)")
        # The hint tells the agent to call this tool through tool_call. Without the tool
        # registered (section disabled, name collision, core API change) the injection
        # would point at something that does not exist, so the hook follows the tool.
        router_hook.register(ctx)
    except Exception as error:  # noqa: BLE001 - never break plugin load over one tool
        logger.warning("tool-routing: could not register delegate_parallel (%s: %s); "
                       "router hook stays off", type(error).__name__, error)


__all__ = ["register"]
