"""The per-tool registration-tier registry and the execution-time fence it powers.

A tool's registration tier (:data:`~tai42_contract.app.RouteAction` —
``read``/``write``/``fenced``/``secret``) is declared once and enforced everywhere. It is
declared programmatically through ``app.tools.register_tier`` (surfaced on the authoring
side under its existing ``app.presets.register_registration_tier`` name — the SAME
registry, no second copy) or declaratively via ``@app.tools.tool(tier=...)``. It gates
two things: AUTHORING a preset over the tool (the presets chokepoint,
``operations/presets.py``) and RUNNING the tool (this fence, at every execution door).

A ``fenced`` or ``secret`` tool runs only for an administrator; ``read``/``write`` tools
carry no tier fence (the caller's authorization at the same seam governs them). A preset
keys on its BASE tool, so a preset authored over a fenced tool inherits the fence at run
time. The fence is one function (:func:`enforce_run_tier`), called by the dispatch gate
(:mod:`tai42_skeleton.tools.dispatch_gate`) at the one ``run_tool`` seam every tool call
goes through.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_contract.app import RouteAction

    from tai42_skeleton.app.server import TaiMCP


class ToolTierRegistry:
    """The one process-shared map ``base_tool -> RouteAction``, reset on every ``start()``.

    Reset so a reload re-imports the tool modules and re-registers cleanly.

    A duplicate registration for a base tool raises loudly: a silent overwrite could swap
    a tool's authorization character out from under both the authoring gate and the run
    fence.
    """

    def __init__(self) -> None:
        """Start with an empty ``base_tool -> RouteAction`` map."""
        self._tiers: dict[str, RouteAction] = {}

    def register(self, base_tool: str, tier: RouteAction) -> None:
        """Register ``tier`` for ``base_tool``; a duplicate base-tool registration raises loudly."""
        if base_tool in self._tiers:
            raise ValueError(f"registration tier for base tool {base_tool!r} is already registered")
        self._tiers[base_tool] = tier

    def get(self, base_tool: str) -> RouteAction | None:
        """The tier registered for ``base_tool``, or ``None`` when none is."""
        return self._tiers.get(base_tool)

    def reset(self) -> None:
        """Clear every registration so a reload re-registers cleanly."""
        self._tiers.clear()


def resolve_run_tier(app: TaiMCP, key: str) -> RouteAction | None:
    """The registration tier governing a RUN of ``key``, or ``None`` when none is declared.

    A preset keys on its base tool, so a registered preset resolves to
    ``spec.base_tool`` first; an extension BRANCH resolves to its origin base
    (``base_of``). The tier is then read for that base tool — a preset over a fenced base,
    and a branch of one, both inherit the fence.
    """
    manager = app.preset_manager
    base = manager.get_spec(key).base_tool if manager.is_registered(key) else key
    base = app.tools.base_of(base)
    return app.tools.tier(base)


def runs_only_for_an_administrator(app: TaiMCP, key: str) -> bool:
    """Whether a run of ``key`` is fenced to an administrator: its governing tier is ``fenced`` or ``secret``."""
    return resolve_run_tier(app, key) in ("fenced", "secret")


async def enforce_run_tier(app: TaiMCP, key: str) -> None:
    """Fence a ``fenced``/``secret`` tool at execution — only an administrator may run it.

    The acting principal must be an administrator, else refuse LOUDLY with the platform's
    ``ForbiddenError`` naming the tool and the tier.

    A non-fenced tool never resolves a caller, so this is a dict read on the hot path.
    ``resolve_caller`` returns an admin with access control off, so the fence bites only
    where the platform fences at all; a background/hook/schedule fire resolves its bound
    execution identity, so the refusal there is a recorded failed run, never a silent
    no-op.
    """
    if not runs_only_for_an_administrator(app, key):
        return
    from tai42_skeleton.operations._authority import resolve_caller
    from tai42_skeleton.operations.errors import ForbiddenError

    caller = await resolve_caller()
    if not caller.is_admin:
        raise ForbiddenError(f"tool {key!r} is {resolve_run_tier(app, key)} and may be run only by an administrator")
