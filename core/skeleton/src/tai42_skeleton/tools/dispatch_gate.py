"""The dispatch gate: the checks every dispatch passes before its tool body runs.

A dispatch is refused here before anything runs — no dispatch scope, no runs-index row, no
invoked-tool deposit. The gate asks, in order, the preset's use of the one ownership check
(a disabled preset, or one out of the caller's reach, is refused; a record out of reach is
never said to exist) and then the run-time tier fence.

The gate is ONE function (:func:`enforce_dispatch_gate`) called at the one seam every door's
tool call goes through, :meth:`~tai42_skeleton.tools.binding.ToolBinding.run_tool`; a tool listing
answers the caller's reach through the same two checks asked once for the whole list
(:func:`tools_in_reach`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.tools.tier import enforce_run_tier, runs_only_for_an_administrator

if TYPE_CHECKING:
    from collections.abc import Iterable

    from tai42_skeleton.app.server import TaiMCP


async def enforce_dispatch_gate(app: TaiMCP, key: str) -> None:
    """Refuse a dispatch of ``key`` the caller may not make, before its body runs.

    Raises the one ownership check's typed error for a preset (or a branch of one) the caller
    may not use, then the fence's ``ForbiddenError`` for a ``fenced``/``secret`` tool a
    non-administrator runs; both are operation errors.
    """
    # Deferred: the ownership module imports the app, which imports this seam.
    from tai42_skeleton.operations.presets.ownership import assert_dispatch_usable

    await assert_dispatch_usable(key)
    await enforce_run_tier(app, key)


async def tools_in_reach(app: TaiMCP, names: Iterable[str]) -> set[str]:
    """The names among ``names`` the dispatch gate admits for the caller.

    A preset (or a branch of one) the caller may not use is left out, and so is a ``fenced``/
    ``secret`` tool for a non-administrator; the presets the caller may use are read once, only
    where a preset is listed, and the caller is resolved once, only where a fenced tool is met.
    """
    from tai42_skeleton.operations._authority import resolve_caller
    from tai42_skeleton.operations.presets.ownership import usable_preset_names

    usable: set[str] | None = None
    is_admin: bool | None = None
    reached: set[str] = set()
    for name in names:
        preset = app.preset_manager.preset_origin(name)
        if preset is not None:
            if usable is None:
                usable = await usable_preset_names()
            if preset not in usable:
                continue
        if runs_only_for_an_administrator(app, name):
            if is_admin is None:
                is_admin = (await resolve_caller()).is_admin
            if not is_admin:
                continue
        reached.add(name)
    return reached
