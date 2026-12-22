"""The dispatch gate: the checks every dispatch passes before its tool body runs.

A dispatch is refused here before anything runs — no dispatch scope, no runs-index row, no
invoked-tool deposit. The gate asks, in order, whether a caller is logged in where a door that
takes its principal from the caller dispatches (with access control on and no execution identity
bound none is, and every such dispatch is refused), the preset's use of the one ownership check (a
disabled preset, or one out of the caller's reach, is refused; a record out of reach is never said
to exist) and then the run-time tier fence.

The gate is ONE function (:func:`enforce_dispatch_gate`) called at the one seam every door's
tool call goes through, :meth:`~tai42_skeleton.tools.binding.ToolBinding.run_tool`; a tool listing
answers the caller's reach through the preset-use and tier checks, asked once for the whole list
(:func:`tools_in_reach`), and is empty where no caller is logged in.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.doors import UndeclaredDoorError
from tai42_kit.doors import lookup_door

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.authz.check import refuse_a_dispatch_with_no_caller
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.tools.run_admission import entering_door_context
from tai42_skeleton.tools.tier import enforce_run_tier, runs_only_for_an_administrator

if TYPE_CHECKING:
    from collections.abc import Iterable

    from tai42_skeleton.app.server import TaiMCP


async def enforce_dispatch_gate(app: TaiMCP, key: str) -> None:
    """Refuse a dispatch of ``key`` the caller may not make, before its body runs.

    Raises the door fault ``MissingDoorContextError`` for an unbound dispatch under no door context;
    then the operation errors: ``PermissionDeniedError`` for a dispatch through a ``caller`` door
    with no caller logged in (:func:`_refuse_a_caller_door_with_no_caller`), the one ownership
    check's typed error for a preset (or a branch of one) the caller may not use, then the fence's
    ``ForbiddenError`` for a ``fenced``/``secret`` tool a non-administrator runs.
    """
    # Deferred: the ownership module imports the app, which imports this seam.
    from tai42_skeleton.operations.presets.ownership import assert_dispatch_usable

    _refuse_a_caller_door_with_no_caller(key)
    await assert_dispatch_usable(key)
    await enforce_run_tier(app, key)


def _no_caller_logged_in() -> bool:
    """Whether no caller is logged in: access control is on and no execution identity is bound."""
    return access_control_settings().enable and get_execution_identity() is None


def _refuse_a_caller_door_with_no_caller(key: str) -> None:
    """Refuse a dispatch of ``key`` through a ``caller`` door with no caller logged in, whatever tool it names.

    A ``caller`` door binds an authenticated caller's execution identity, which the ``run_tool``
    seam decides on inside the scope. The door is the one the dispatch's context names — a nested
    dispatch's is its outermost's. Under any other door, and with an execution identity bound, the
    step decides nothing. A dispatch under no door context is refused as the admission refuses it; a
    door the registry does not hold is the admission's refusal, next and before any row, in the door
    check's words — the step decides nothing for it.
    """
    if get_execution_identity() is not None:
        return
    context = entering_door_context(key)
    try:
        declaration = lookup_door(context.door)
    except UndeclaredDoorError:
        return
    if declaration.identity == "caller" and _no_caller_logged_in():
        refuse_a_dispatch_with_no_caller()


async def tools_in_reach(app: TaiMCP, names: Iterable[str]) -> set[str]:
    """The names among ``names`` the dispatch gate's preset-use and tier checks admit for the caller.

    With no caller logged in none is admitted and no caller is resolved. Otherwise a preset (or a
    branch of one) the caller may not use is left out, and so is a ``fenced``/``secret`` tool for a
    non-administrator; the presets the caller may use are read once, only where a preset is listed,
    and the caller is resolved once, only where a fenced tool is met.
    """
    from tai42_skeleton.operations._authority import resolve_caller
    from tai42_skeleton.operations.presets.ownership import usable_preset_names

    if _no_caller_logged_in():
        return set()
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
