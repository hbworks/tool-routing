"""tool-routing: inject a cache-safe tool-routing rule into every new session."""

import logging

try:
    from . import router_hook
    from .section import POSITION, SECTION_ID, PromptSection
except (ImportError, ValueError):  # loaded as a top-level module (tests, host isolation)
    import router_hook  # type: ignore
    from section import POSITION, SECTION_ID, PromptSection  # type: ignore

logger = logging.getLogger(__name__)


def register(ctx):
    """Register the system prompt section and the independent router hooks."""
    # Diagnosis line: WARNING only when the router is enabled (where a missing token
    # fails open silently); INFO on the section-only default so a deliberate
    # router_enabled=false does not warn on every load. INFO may be dropped by the
    # session-side log level.
    _probe = router_hook.RouterHook(get_config=getattr(ctx, "get_config", None))
    _log = logger.warning if _probe.enabled() else logger.info
    _log("tool-routing: loaded %s (router enabled=%s url=%s model=%s threshold=%s key=%s)",
         __file__, _probe.enabled(), _probe.url(), _probe.model(), _probe.threshold(),
         "set" if _probe.api_key() else "MISSING")
    if _probe.enabled() and not _probe.api_key():
        # WARNING, not INFO: a missing token makes every router call 401 and the hook
        # fail open silently. This is the line that would have saved a session.
        logger.warning("tool-routing: router is enabled but no bearer token resolved; "
                       "set plugins.entries.tool-routing.settings.router_api_key_file "
                       "to the profile's .env (the gateway does not inherit it)")
    getter = getattr(ctx, "get_config", None)
    source = None
    try:
        source = PromptSection(get_config=getter if callable(getter) else None)
    except Exception as exc:
        logger.warning("tool-routing: prompt section unavailable (%s: %s); "
                       "router hooks still register", type(exc).__name__, exc)
    if source is not None and source.enabled():
        limit = source.max_chars()
        try:
            ctx.register_system_prompt_section(SECTION_ID, source.render, position=POSITION, max_chars=limit)
        except Exception as exc:
            logger.warning("tool-routing: could not register the prompt section (%s: %s); "
                           "router hooks still register", type(exc).__name__, exc)
        else:
            logger.info(
                "tool-routing: registered system prompt section %s (position=%s, max_chars=%d, default=%d chars)",
                SECTION_ID,
                POSITION,
                limit,
                len(source.default_text()),
            )
    else:
        logger.info(
            "tool-routing: no section registered "
            "(plugins.entries.tool-routing.settings.enabled=false or an unreadable default); "
            "router hooks are independent"
        )
    # The delegate tool is gone on purpose: a plugin handler never receives
    # `parent_agent`, so it cannot start a delegation (core rejects a dict result first,
    # then "needs an agent context"). The split constraint now lives at the boundary —
    # router_hook's pre_tool_call rejects a one-task `delegate_task` on a split turn.
    # The hook and guard name only core tools (`delegate_task`, `clarify`), so they are
    # independent of the section: disabling the section must not disable the router.
    router_hook.register(ctx)


__all__ = ["register"]
