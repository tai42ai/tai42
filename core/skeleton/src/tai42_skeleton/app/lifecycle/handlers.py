"""The lifecycle handler registries and the runners that fire them."""

import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from tai42_contract.backend import FleetOpApplied
from tai42_contract.template import TemplateEviction

from tai42_skeleton.app.epoch import current_epoch
from tai42_skeleton.app.lifecycle.errors import LifecycleHandlersError, UnknownToolKindError
from tai42_skeleton.app.lifecycle.handler_table import HandlerTable
from tai42_skeleton.app.lifecycle.state import LifecycleState

logger = logging.getLogger(__name__)


class LifecycleHandlersMixin(LifecycleState):
    """Registries and runners for the app's lifecycle handlers.

    Holds the startup, reload, post-swap, fleet-op-applied, template-evicted, boot-env, shutdown,
    and tool-reloader registries and the runners that fire each set at the right phase.
    """

    def _register(self, table: HandlerTable, name: str, handler: Callable) -> None:
        """Register ``handler`` in ``table``: for its generation where a manifest row imports its module."""
        if any(row.imports(handler.__module__) for row in self._importing_rows):
            table.register_for_generation(name, handler)
        else:
            table[name] = handler

    def _on_startup(self, func: Callable):
        self._register(self._startup_handlers, f"{func.__module__}.{func.__qualname__}", func)
        return func

    def _on_reload(self, func: Callable):
        """Register a handler to re-run after every in-place re-init."""
        self._register(self._reload_handlers, f"{func.__module__}.{func.__qualname__}", func)
        return func

    def _on_post_swap(self, func: Callable):
        """Register a handler run on the serving loop once its generation serves.

        At boot and after every epoch swap: a loop-affine background loop it establishes attaches to
        the serving loop, and an act it awaits acts for the generation that serves. Never run with
        the per-epoch handlers, which run while the generation is still being built.
        """
        self._register(self._post_swap_handlers, f"{func.__module__}.{func.__qualname__}", func)
        return func

    def _register_periodic_loop(self, cancel: Callable[[], Awaitable[None]]) -> None:
        """Hand the serving generation the loop ``cancel`` ends: the generation's retire ends it."""
        current_epoch().register_periodic_loop(cancel)

    def _on_fleet_op_applied(self, func: Callable):
        """Register a handler fired with the applied op (effects, budget) after every bus op and the resync."""
        self._register(self._fleet_op_applied_handlers, f"{func.__module__}.{func.__qualname__}", func)
        return func

    def _on_template_evicted(self, func: Callable[[TemplateEviction], Any]) -> Callable[[TemplateEviction], Any]:
        """Register a synchronous handler fired with every template eviction this process applies.

        A coroutine function is refused: the eviction seams are synchronous and call it inline.
        """
        if inspect.iscoroutinefunction(func):
            raise TypeError(f"template eviction handler {func.__qualname__!r} must be synchronous")
        self._register(self._template_evicted_handlers, f"{func.__module__}.{func.__qualname__}", func)
        return func

    def _on_boot_env_applied(self, func: Callable[[], Any]) -> Callable[[], Any]:
        """Register a synchronous handler fired once the cold-boot env bridge has applied the stored env.

        Keyed by qualified name so a repeat registration replaces rather than accumulates. A
        coroutine function is refused: the bridge calls it inline.
        """
        if inspect.iscoroutinefunction(func):
            raise TypeError(f"boot env handler {func.__qualname__!r} must be synchronous")
        self._boot_env_handlers[f"{func.__module__}.{func.__qualname__}"] = func
        return func

    def _fire_boot_env_applied(self) -> None:
        """Call every boot env handler, in registration order; a raising handler propagates."""
        for handler in list(self._boot_env_handlers.values()):
            handler()

    def _fire_template_evicted(self, eviction: TemplateEviction) -> None:
        """Call every template eviction handler, in registration order; a raising handler propagates."""
        for handler in list(self._template_evicted_handlers.values()):
            handler(eviction)

    def _tool_reloader(self, kind: str) -> Callable:
        """Register an ``(action, name) -> dict`` reloader for one tool kind.

        Last registration wins (module re-imports re-run the decorator).
        """

        def decorator(func: Callable) -> Callable:
            self._register(self._tool_reloaders, kind, func)
            return func

        return decorator

    async def _run_tool_reload(self, kind: str, action: str, name: str) -> dict[str, Any]:
        """Apply one tool reload/remove via the registered reloader.

        Raises :class:`UnknownToolKindError` on an unknown kind; an unknown action and a failing
        reloader raise too.
        """
        if action not in ("reload", "remove"):
            raise ValueError(f"Unknown tool-reload action {action!r} (expected 'reload' or 'remove')")
        reloader = self._tool_reloaders.get(kind)
        if reloader is None:
            raise UnknownToolKindError(kind, self._tool_reloaders)
        if inspect.iscoroutinefunction(reloader):
            result = await reloader(action, name)
        else:
            result = reloader(action, name)
        return result or {"kind": kind, "action": action, "name": name, "status": "ok"}

    def _on_shutdown(self, func: Callable):
        self._shutdown_handlers[f"{func.__module__}.{func.__qualname__}"] = func
        return func

    async def _run_handlers(self, handlers: list[Callable], raise_on_error: bool = False):
        """Run lifecycle handlers, always attempting every handler.

        The shutdown path swallows-and-logs so teardown reaches every handler; the startup and
        reload paths pass ``raise_on_error`` so a failed handler surfaces loudly instead of leaving
        a healthy-looking half-initialized app or reporting a successful reload with missing tools.
        """
        errors: list[tuple[str, Exception]] = []
        for handler in handlers:
            try:
                if inspect.iscoroutinefunction(handler):
                    await handler()
                else:
                    handler()
            except Exception as e:
                logger.error(f"Error in lifecycle handler {handler.__name__}: {e}", exc_info=True)
                errors.append((handler.__name__, e))
        if raise_on_error and errors:
            raise LifecycleHandlersError(errors)

    async def _run_post_swap_handlers(self, *, raise_on_error: bool) -> None:
        """Run the post-swap handlers, in registration order, on the CURRENT serving loop.

        The caller guarantees this runs on the real serving loop with the target
        generation already installed as ``current_epoch()``: at boot inside
        ``app_context``, and after every epoch swap inside the build+swap primitive. A
        handler that establishes a loop-affine loop (re)starts it here and registers it with
        the live generation, so the loop attaches to the serving loop and retires with its epoch.
        Boot raises on failure (a broken boot must not look healthy); a post-swap reload
        does not — the fresh epoch already serves, so a handler's fault is logged at error
        but never unwinds the completed swap.
        """
        await self._run_handlers(list(self._post_swap_handlers.values()), raise_on_error=raise_on_error)

    async def _run_fleet_op_applied_handlers(self, applied: FleetOpApplied) -> None:
        """Fire every ``on_fleet_op_applied`` handler with the applied op, its effects and the apply budget.

        A raising handler propagates (fail-loud), turning the op's terminal reply into ``failed`` —
        the post-apply obligation is part of the op applying.
        """
        for handler in list(self._fleet_op_applied_handlers.values()):
            if inspect.iscoroutinefunction(handler):
                await handler(applied)
            else:
                handler(applied)

    def _epoch_handlers(self) -> list[Callable]:
        """The ONE ordered per-epoch handler list: startup handlers then reload handlers.

        De-duplicated by qualified name so a handler registered on BOTH hooks (the
        presets/sub-MCP/studio rehydration set) runs exactly once per epoch build. First-occurrence
        order is preserved, so the startup ordering — including presets-before-sub-MCP — holds; the
        reload-only handlers append after. Every startup handler runs per epoch (eager provider init
        included), so a rebuilt epoch's providers are instantiated before its first request.
        """
        return list({**self._startup_handlers, **self._reload_handlers}.values())
