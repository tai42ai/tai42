"""Stand-ins for the app a plugin registers into at import, and the re-imports that re-run it.

Each facet records what a plugin's modules register through ``tai42_app`` so a test can read it
back; ``registrations_loader`` imports a module under a fresh recording app,
``package_reimport`` re-imports a whole package as the host's reload does, and
``registrations_kept`` keeps what a re-import registers out of an app's facets.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager
from types import ModuleType
from typing import Any

from tai42_contract.app import tai42_app

__all__ = [
    "RecordingBackends",
    "RecordingExtensions",
    "RecordingLifecycle",
    "RecordingStorage",
    "RecordingTools",
    "package_reimport",
    "registrations_kept",
    "registrations_loader",
]


class _RecordingFacet(ABC):
    """A facet that records registrations, each kind on an attribute of its own."""

    @abstractmethod
    def registrations(self) -> dict[str, Any]:
        """A copy of every registration the facet holds, keyed by the attribute that holds it."""


class RecordingTools(_RecordingFacet):
    """The ``tools`` facet: each registered tool by its function's name in ``registered``, its tags in ``tags``."""

    def __init__(self) -> None:
        """Start with no tool registered."""
        self.registered: dict[str, Callable[..., Any]] = {}
        self.tags: dict[str, set[str]] = {}

    def registrations(self) -> dict[str, Any]:
        """A copy of the registered tools and their tags."""
        return {"registered": dict(self.registered), "tags": dict(self.tags)}

    def tool(self, func: Callable[..., Any] | None = None, /, *args: Any, **kwargs: Any) -> Any:  # noqa: ARG002 - the facet takes them; a recording keeps the tags alone
        """Register ``func``, or return the decorator that registers the function it is given."""
        tags = kwargs.get("tags", set())

        def register(f: Callable[..., Any]) -> Callable[..., Any]:
            self.registered[f.__name__] = f
            self.tags[f.__name__] = tags
            return f

        return register(func) if callable(func) else register


class RecordingExtensions(_RecordingFacet):
    """The ``extensions`` facet: each registered factory by its name in ``registered``, with its kind.

    ``tool_refs`` holds the tool-references extractor of each extension that declares one.
    """

    def __init__(self) -> None:
        """Start with no extension registered."""
        self.registered: dict[str, tuple[Any, Callable[..., Any]]] = {}
        self.tool_refs: dict[str, Callable[..., Any]] = {}

    def registrations(self) -> dict[str, Any]:
        """A copy of the registered factories and of the declared extractors."""
        return {"registered": dict(self.registered), "tool_refs": dict(self.tool_refs)}

    def extension(
        self,
        f: Callable[..., Any] | None = None,
        *,
        kind: Any = None,
        name: str | None = None,
        tool_refs: Callable[..., Any] | None = None,
    ) -> Any:
        """Register ``f`` under ``name``, or return the decorator that registers the factory it is given."""

        def register(func: Callable[..., Any]) -> Callable[..., Any]:
            self.registered[name or func.__name__] = (kind, func)
            if tool_refs is not None:
                self.tool_refs[name or func.__name__] = tool_refs
            return func

        return register(f) if callable(f) else register


class RecordingBackends(_RecordingFacet):
    """The ``backends`` facet: the registered class in ``registered_cls``, its one instance in ``instance``."""

    def __init__(self) -> None:
        """Start with no backend registered."""
        self.registered_cls: type | None = None
        self.instance: Any = None

    def registrations(self) -> dict[str, Any]:
        """The registered class and its instance."""
        return {"registered_cls": self.registered_cls, "instance": self.instance}

    def register_backend(self, cls: type | None = None) -> Any:
        """Register ``cls`` and build its instance, or return the decorator that does so."""

        def register(klass: type) -> type:
            self.registered_cls = klass
            self.instance = klass()
            return klass

        return register(cls) if cls is not None else register


class RecordingStorage(_RecordingFacet):
    """The ``storage`` facet's registration: the registered storage class in ``registered``."""

    def __init__(self) -> None:
        """Start with no storage registered."""
        self.registered: type | None = None

    def registrations(self) -> dict[str, Any]:
        """The registered storage class."""
        return {"registered": self.registered}

    def register_storage(self, cls: type | None = None) -> Any:
        """Register ``cls``, or return the decorator that registers the class it is given."""

        def register(target: type) -> type:
            self.registered = target
            return target

        return register(cls) if cls is not None else register


class RecordingLifecycle(_RecordingFacet):
    """The ``lifecycle`` facet's hook registrations, each kind in its own list in registration order.

    ``drain_exemptions`` counts the calls of ``exempt_current_request_from_drain``.
    """

    def __init__(self) -> None:
        """Start with no hook registered and no exemption asked."""
        self.startup_hooks: list[Callable[..., Any]] = []
        self.shutdown_hooks: list[Callable[..., Any]] = []
        self.reload_hooks: list[Callable[..., Any]] = []
        self.post_swap_hooks: list[Callable[..., Any]] = []
        self.fleet_op_applied_hooks: list[Callable[..., Any]] = []
        self.periodic_loops: list[Callable[[], Awaitable[None]]] = []
        self.drain_exemptions: int = 0

    def registrations(self) -> dict[str, Any]:
        """A copy of each hook list."""
        return {
            "startup_hooks": list(self.startup_hooks),
            "shutdown_hooks": list(self.shutdown_hooks),
            "reload_hooks": list(self.reload_hooks),
            "post_swap_hooks": list(self.post_swap_hooks),
            "fleet_op_applied_hooks": list(self.fleet_op_applied_hooks),
            "periodic_loops": list(self.periodic_loops),
        }

    def on_startup(self, func: Callable[..., Any]) -> Callable[..., Any]:
        """Record a startup hook."""
        self.startup_hooks.append(func)
        return func

    def on_shutdown(self, func: Callable[..., Any]) -> Callable[..., Any]:
        """Record a shutdown hook."""
        self.shutdown_hooks.append(func)
        return func

    def on_reload(self, func: Callable[..., Any]) -> Callable[..., Any]:
        """Record a reload hook."""
        self.reload_hooks.append(func)
        return func

    def on_post_swap(self, func: Callable[..., Any]) -> Callable[..., Any]:
        """Record a post-swap hook."""
        self.post_swap_hooks.append(func)
        return func

    def on_fleet_op_applied(self, func: Callable[..., Any]) -> Callable[..., Any]:
        """Record a fleet-op-applied hook."""
        self.fleet_op_applied_hooks.append(func)
        return func

    def register_periodic_loop(self, cancel: Callable[[], Awaitable[None]]) -> None:
        """Record a periodic loop by its cancel."""
        self.periodic_loops.append(cancel)

    def exempt_current_request_from_drain(self) -> None:
        """Count one exemption."""
        self.drain_exemptions += 1


@contextmanager
def registrations_loader[A](make_app: Callable[[], A]) -> Iterator[Callable[[str], A]]:
    """Yield ``load(module_name)``, which (re)imports the module under a new ``make_app()`` and returns that app.

    The app bound on entry is bound again on exit.
    """
    with ExitStack() as bindings:

        def load(module_name: str) -> A:
            app = make_app()
            bindings.enter_context(tai42_app.bound(app))
            if module_name in sys.modules:
                importlib.reload(sys.modules[module_name])
            else:
                importlib.import_module(module_name)
            return app

        yield load


def _loaded_modules(package: str) -> list[str]:
    return [name for name in sys.modules if name.split(".")[0] == package]


@contextmanager
def package_reimport(package: ModuleType) -> Iterator[Callable[[], ModuleType]]:
    """Yield ``reimport()``, which drops every module of ``package`` and imports each again, root first.

    ``reimport`` returns the fresh root module. The modules loaded on entry are put back on exit.
    """
    root = package.__name__
    names = [root] + [info.name for info in pkgutil.walk_packages(package.__path__, prefix=f"{root}.")]
    kept = {name: sys.modules[name] for name in _loaded_modules(root)}

    def reimport() -> ModuleType:
        for name in _loaded_modules(root):
            del sys.modules[name]
        for name in names:
            importlib.import_module(name)
        fresh = sys.modules[root]
        if fresh is package:
            raise AssertionError(f"re-importing {root} handed back the module loaded before it")
        return fresh

    try:
        yield reimport
    finally:
        for name in _loaded_modules(root):
            del sys.modules[name]
        sys.modules.update(kept)


@contextmanager
def registrations_kept(app: object) -> Iterator[None]:
    """Hold each recording facet of ``app`` on a copy of its registrations for the block.

    What the block registers lands in the copies; on exit each facet holds again what it held on
    entry.
    """
    kept: list[tuple[_RecordingFacet, dict[str, Any]]] = []
    for facet in vars(app).values():
        if isinstance(facet, _RecordingFacet):
            copies = facet.registrations()
            kept.append((facet, {name: getattr(facet, name) for name in copies}))
            vars(facet).update(copies)
    try:
        yield
    finally:
        for facet, originals in kept:
            vars(facet).update(originals)
