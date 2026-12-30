"""The dispatch gate: the checks every dispatch passes before its tool body runs.

A dispatch is refused here before anything runs — no dispatch scope, no runs-index row, no
invoked-tool deposit. The gate asks, in order, whether a caller is logged in where a door that
takes its principal from the caller dispatches (with access control on and no execution identity
bound none is, and every such dispatch is refused), whether the dispatch's reach holds the name, and
then the run-time tier fence.

The reach is the caller's view, and the names the records in flight hold with their owners' right. A preset
and a mounted server's tool are in it where whoever the name is asked of may use the preset, or the server's
connector; every other tool is in every view. A name
out of it is refused with one answer whatever the cause, so it never says that a record exists; a name a
record holds that names something deleted says so.

The gate is ONE function (:func:`enforce_dispatch_gate`) called at the one seam every door's
tool call goes through, :meth:`~tai42_skeleton.tools.binding.ToolBinding.run_tool`; a tool listing
answers the same reach, asked once for the whole list (:func:`tools_in_reach`), and is empty where no
caller is logged in. A run that names tools it dispatches later has them refused in the gate's words
before it starts (:func:`refuse_unreached`).
"""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING

from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.doors import UndeclaredDoorError
from tai42_kit.doors import lookup_door
from tai42_kit.ownership import held_name_gone

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.authz.check import refuse_a_dispatch_with_no_caller
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.providers.registry import ConnectorUse
from tai42_skeleton.tools.door_run import outermost_run
from tai42_skeleton.tools.run_admission import entering_door_context
from tai42_skeleton.tools.stage_frames import current_record_frames
from tai42_skeleton.tools.tier import enforce_run_tier, runs_only_for_an_administrator

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from tai42_skeleton.app.server import TaiMCP
    from tai42_skeleton.tools.binding.errors import UnreachedToolError
    from tai42_skeleton.tools.held_names import HeldNames


async def enforce_dispatch_gate(app: TaiMCP, key: str) -> ConnectorUse | None:
    """Refuse a dispatch of ``key`` the caller may not make, before its body runs.

    Raises the door fault ``MissingDoorContextError`` for an unbound dispatch under no door context;
    then the operation errors: ``PermissionDeniedError`` for a dispatch through a ``caller`` door
    with no caller logged in (:func:`_refuse_a_caller_door_with_no_caller`), ``UnreachedToolError`` for a
    name the dispatch's reach does not hold, then the fence's ``ForbiddenError`` for a
    ``fenced``/``secret`` tool a non-administrator runs. Returns the use of the connector it read for
    a mounted server's tool, ``None`` where it read none.
    """
    # Deferred: the ownership module imports the app, which imports this seam.
    from tai42_skeleton.operations.presets.ownership import assert_dispatch_usable

    _refuse_a_caller_door_with_no_caller(key)
    if await app._tool_binding.resolve_door_target(key) is None:
        await _refuse_an_unbound_name(app, key)
    await assert_dispatch_usable(key)
    admitted = await _admitted_connector_use(app, key)
    await enforce_run_tier(app, key)
    return admitted


async def _admitted_connector_use(app: TaiMCP, key: str) -> ConnectorUse | None:
    """The use of its connector ``key``, a mounted server's tool, is dispatched by; refused where they may not use it.

    It is asked of the owner of the innermost record in flight that holds it, of the caller where none does.
    ``None`` for a tool of no connector or of everyone's, and where no principal acts.
    """
    from tai42_skeleton.tools.binding.errors import UnreachedToolError
    from tai42_skeleton.tools.held_names import HeldNames

    connector_id = _not_everyones(app, [key]).get(key)
    if connector_id is None:
        return None
    asker = await HeldNames.in_flight().owner_holding(key)
    if key not in await _of_usable_connectors({key: (connector_id, asker)}):
        raise UnreachedToolError(key)
    principal = _asked_of(asker)
    return None if principal is None else ConnectorUse(connector_id, principal)


async def _refuse_an_unbound_name(app: TaiMCP, key: str) -> None:
    """Refuse the dispatch of ``key``, which no tool is bound to: as deleted where a record holds it and it is.

    With no execution identity bound, a name no record holds is left to the door's own call, whose
    handle may carry the tool it was built over.
    """
    from tai42_skeleton.tools.held_names import HeldNames

    held = _fired_from_a_record(key) or await HeldNames.in_flight().owner_holding(key) is not None
    if held or app._tool_binding._bound_execution_identity() is not None:
        raise await _unbound_refusal(key, held=held)


async def _unbound_refusal(key: str, *, held: bool) -> UnreachedToolError:
    """The refusal of ``key``, which no tool is bound to: deleted where it is ``held`` and nothing stands there."""
    from tai42_skeleton.operations.presets.taken_name import standing_holder
    from tai42_skeleton.tools.binding.errors import UnreachedToolError

    deleted = held and await standing_holder(key) is None
    return UnreachedToolError(key, held_name_gone("tool", key) if deleted else None)


def _fired_from_a_record(key: str) -> bool:
    """Whether ``key`` is the name a hook, a schedule or a route holds: the outermost dispatch of a door acting for one.

    A run carried to such a door under record frames dispatches a name its own run made, and a command server's
    call one its code made.
    """
    # Imported here: the command server's calls run through this seam.
    from tai42_skeleton.connectors.command_server.platform_calls import CODE_DOOR

    if not outermost_run() or current_record_frames():
        return False
    door = entering_door_context(key).door
    try:
        return door != CODE_DOOR.name and lookup_door(door).identity == "record"
    except UndeclaredDoorError:
        return False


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


async def tools_in_reach(app: TaiMCP, names: Iterable[str], held: HeldNames | None = None) -> set[str]:
    """The names among ``names`` the dispatch gate admits for the caller: their view, less the tools fenced to them.

    With no caller logged in none is admitted and no caller is resolved. A name one of the records in
    flight holds, or one of ``held``'s where it is given, is used with that record's owner's right. A
    ``fenced``/``secret`` tool is left out for a non-administrator; the caller is resolved once, only where
    one is met.
    """
    from tai42_skeleton.operations._authority import resolve_caller
    from tai42_skeleton.tools.held_names import HeldNames

    if _no_caller_logged_in():
        return set()
    viewed = await _viewed(app, names, HeldNames.in_flight() if held is None else held)
    fenced = {name for name in viewed if runs_only_for_an_administrator(app, name)}
    if fenced and not (await resolve_caller()).is_admin:
        return viewed - fenced
    return viewed


async def refuse_unreached(app: TaiMCP, names: Sequence[str]) -> None:
    """Refuse the first of ``names`` a dispatch made here may not name, in the words its dispatch is refused with.

    The tier fence is no part of it. Raises :class:`~tai42_skeleton.tools.binding.errors.UnreachedToolError`.
    """
    from tai42_skeleton.tools.binding.errors import UnreachedToolError
    from tai42_skeleton.tools.held_names import HeldNames

    held = HeldNames.in_flight()
    viewed = await _viewed(app, names, held)
    for name in names:
        bound = await tai42_app.tools.has_tool(name)
        if bound and name in viewed:
            continue
        holder = await held.owner_holding(name)
        raise UnreachedToolError(name) if bound else await _unbound_refusal(name, held=holder is not None)


async def own_view(app: TaiMCP, names: Iterable[str]) -> set[str]:
    """The names among ``names`` the acting principal may use with their own right, whatever records are in flight.

    The tier fence is no part of it: a ``fenced``/``secret`` tool is in every view.
    """
    from tai42_skeleton.tools.held_names import HeldNames

    return await _viewed(app, names, HeldNames(()))


async def _viewed(app: TaiMCP, names: Iterable[str], held: HeldNames) -> set[str]:
    """``names`` less each preset, branch of one or mounted server's tool that whoever it is asked of may not use.

    The presets' records are read once, only where a preset is listed.
    """
    from tai42_skeleton.tools.binding.errors import UnreachedToolError

    viewed = set(names)
    presets, connectors = owned_behind(app, viewed)
    askers: dict[str, str | None] = {}
    for name in [*presets, *connectors]:
        with suppress(UnreachedToolError):
            askers[name] = await held.owner_holding(name)
    viewed -= presets.keys() | connectors.keys()
    viewed |= await _of_usable_presets({name: (presets[name], askers[name]) for name in askers if name in presets})
    return viewed | await _of_usable_connectors(
        {name: (connectors[name], askers[name]) for name in askers if name in connectors}
    )


async def _of_usable_presets(asked: Mapping[str, tuple[str, str | None]]) -> set[str]:
    """The names of ``asked``, each with its preset and whom it is asked of, whose preset they may use."""
    from tai42_skeleton.operations.presets.ownership import usable_preset_names, usable_presets_by

    askers = {asker for _preset, asker in asked.values()}
    if not askers:
        return set()
    usable: dict[str | None, set[str]]
    usable = {None: await usable_preset_names()} if askers == {None} else await usable_presets_by(askers)
    return {name for name, (preset, asker) in asked.items() if preset in usable[asker]}


def owned_behind(app: TaiMCP, names: Iterable[str]) -> tuple[dict[str, str], dict[str, str]]:
    """The owned record behind each of ``names``: the preset it is or is a branch of, else its server's connector.

    The presets by name, then the connectors by name. A tool nobody owns, an installed item's connector's
    among them, is in neither.
    """
    asked = set(names)
    presets = {name: preset for name in asked if (preset := app.preset_manager.preset_origin(name)) is not None}
    return presets, _not_everyones(app, asked - presets.keys())


def _not_everyones(app: TaiMCP, names: Iterable[str]) -> dict[str, str]:
    """The connector of each mounted server's tool among ``names``, less the connectors everyone may use, by name."""
    everyones = registry.everyones_connectors()
    serving = app._tool_binding.serving_connectors(names)
    return {name: connector_id for name, connector_id in serving.items() if connector_id not in everyones}


def _asked_of(asker: str | None) -> str | None:
    """The principal a name is asked of: the record's owner ``asker``, the acting one where no record holds it."""
    return acting_principal() if asker is None else asker


async def _of_usable_connectors(asked: Mapping[str, tuple[str, str | None]]) -> set[str]:
    """The names of ``asked``, each with its connector and whom it is asked of, whose connector they may use.

    Asked of the caller, ``None``, where no principal acts, a name is of the whole list. Each principal's connectors
    are read once.
    """
    principals = {name: _asked_of(asker) for name, (_connector, asker) in asked.items()}
    usable = {
        principal: await registry.connectors_usable(principal)
        for principal in set(principals.values())
        if principal is not None
    }
    return {
        name
        for name, (connector_id, _asker) in asked.items()
        if (principal := principals[name]) is None or connector_id in usable[principal]
    }
