"""Mechanical certification of a backend's declarations.

The bar a vendor binding has to clear is "declare a runtime and implement it";
everything else is the host's. That bar is only real if it is executable, so the
rules are checks that run rather than a review checklist: a plugin adds a
five-line test calling :func:`check_backend_declarations` and gets the same
verdict the launch path enforces, and one calling :func:`check_tool_surface` over the
tools it registers.

pytest-free and dependency-free, so it ships in the wheel and any test runner
can call it.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Mapping, Set

from tai42_contract.backend.runtime import CONSUMING_RUNTIME, BackendRuntime

from tai42_kit.backend.base import ManagedBackend
from tai42_kit.backend.declarations import (
    _UNDECLARED,
    OVERRIDDEN_LAUNCH_VERDICT,
    _declared,
    check_runtime_declarations,
)
from tai42_kit.backend.tool_surface import BACKEND_TOOL_TAG, BACKEND_TOOLS

# Signal installs a runtime may never make: the host owns the process's signal
# disposition, ``add_signal_handler`` is last-writer-wins, and ``signal.signal``
# is a C-level rebind that removes asyncio's signal machinery outright.
_FORBIDDEN_SIGNAL_CALLS = re.compile(r"add_signal_handler|signal\s*\.\s*signal\s*\(")


def check_backend_declarations(backend: object) -> list[str]:
    """Every way ``backend`` and its runtimes fail the shared-base contract.

    An empty list is the certification: this backend gets readiness gating,
    composed shutdown wiring, drain-on-cancellation and (where declared) pool
    turnover from the base, with no host-shaped code of its own.
    """
    if not isinstance(backend, ManagedBackend):
        return [f"{type(backend).__name__} is not a ManagedBackend, so the shared launch lifecycle does not drive it"]

    cls = type(backend)
    problems: list[str] = []
    if cls.launch is not ManagedBackend.launch:
        problems.append(OVERRIDDEN_LAUNCH_VERDICT.format(backend=cls.__name__))
    if _declared(cls, "label") is _UNDECLARED:
        problems.append(f"{cls.__name__} declares no label, so its operator-facing messages cannot name it")

    runtimes = _declared(cls, "runtimes")
    if runtimes is _UNDECLARED or not runtimes:
        problems.append(f"{cls.__name__} declares no runtimes, so no launch subcommand resolves")
        return problems

    for subcommand, runtime_cls in runtimes.items():
        declared_name = _declared(runtime_cls, "name")
        if declared_name is not _UNDECLARED and declared_name != subcommand:
            problems.append(
                f"{cls.__name__} maps subcommand {subcommand!r} to {runtime_cls.__name__}, which names itself "
                f"{declared_name!r}"
            )
        problems.extend(check_runtime_declarations(runtime_cls))
        problems.extend(_forbidden_signal_calls(runtime_cls))

    if any(runtime_cls.consumes_work for runtime_cls in runtimes.values()) and CONSUMING_RUNTIME not in runtimes:
        problems.append(
            f"{cls.__name__} names its consuming runtime something other than {CONSUMING_RUNTIME!r}: the host "
            "sniffs argv for that name before this module is imported, so the resolved manifest is never "
            "exported into this process"
        )

    return problems


def check_tool_surface(tools: Mapping[str, Set[str]]) -> list[str]:
    """Every way a backend's registered tools differ from the ``backend_*`` surface.

    ``tools`` maps each tool the backend registered to its tags. An empty list is the
    certification: every tool of :data:`~tai42_kit.backend.tool_surface.BACKEND_TOOLS` is
    registered under the ``backend`` tag, and no other ``backend_*`` tool is.
    """
    problems = [f"{tool} is not registered" for tool in BACKEND_TOOLS if tool not in tools]
    problems.extend(
        f"{tool} is registered without the {BACKEND_TOOL_TAG!r} tag"
        for tool in BACKEND_TOOLS
        if tool in tools and BACKEND_TOOL_TAG not in tools[tool]
    )
    problems.extend(
        f"{tool} is registered outside the backend tool surface"
        for tool in sorted(tools)
        if tool.startswith("backend_") and tool not in BACKEND_TOOLS
    )
    return problems


def _forbidden_signal_calls(runtime_cls: type[BackendRuntime]) -> list[str]:
    """Signal installs found in ``runtime_cls``'s class body or its module.

    A vendor binding that installs a handler destroys the composed chain the host
    depends on for its teardown, and the damage is invisible until a real signal
    arrives — so it is caught by reading the source rather than by running it.

    The MODULE is read too, not just the class body: a ``request_drain`` that
    delegates to a module-level helper installs the handler just as effectively,
    and only the wider read sees it.
    """
    scopes: list[tuple[str, str]] = []
    try:
        scopes.append(("class body", inspect.getsource(runtime_cls)))
        module = inspect.getmodule(runtime_cls)
        if module is not None:
            scopes.append(("module", inspect.getsource(module)))
    except OSError:
        # One handler for both reads: a runtime the certifier cannot read is not
        # a runtime it can certify, wherever the read stopped.
        return [f"{runtime_cls.__name__} has no readable source, so its signal usage cannot be certified"]
    for scope, source in scopes:
        if _FORBIDDEN_SIGNAL_CALLS.search(source):
            return [
                f"{runtime_cls.__name__} installs its own signal handler ({scope}): the host owns the process's "
                "signal disposition and composes every subscriber, so a runtime requests a drain instead"
            ]
    return []
