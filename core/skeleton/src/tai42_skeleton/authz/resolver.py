"""Resolve a dispatched tool name to the operation it runs and the arguments of each call it makes of it.

A projected operation can be reached under a DIFFERENT name: an extension branch
(``_extend_tools``) or a preset baked over it (``PresetManager.get_spec(name)
.base_tool``), possibly layered. The tool-edge authorization keys on operation
metadata AND on the call's arguments — the concrete resource path a dispatch targets
is synthesized from them — so it must chase both derivative maps, recursively, back
to the base, making the arguments of each preset on the way as its live tool makes them
and reading which calls each branch declares it makes of the tool it extends.

If the base resolves to a projected operation, its metadata and the effective
arguments of each call are returned. If it resolves to anything else — a NON-operation tool (toolbox,
plugin, keep-set), or a registered operation the projection did not make a tool, which the
dispatch answers as an unknown tool — ``None`` is returned: per-tool authorization for those
is out of scope.
Neither answer is valid unless the operation surface is SETTLED, so mid-rebuild there
is a third answer, a loud refusal.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

from fastmcp.exceptions import FastMCPError
from tai42_contract.errors import UnavailableError

from tai42_skeleton.app.reload_gate import REJECT_MESSAGE
from tai42_skeleton.core.settled_name import settle_name
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.registry import operation_registry

if TYPE_CHECKING:
    from tai42_skeleton.operations.registry import OperationMetadata


class OperationSurfaceUnsettledError(UnavailableError):
    """A dispatched name cannot be resolved to an authorizable target while the operation surface rebuilds.

    A reload clears the registry, repopulates it, and only then lets the routers re-attach
    each record's route, all while the serving loop keeps dispatching. Inside that window
    neither an absent name nor a present record is evidence, so the resolver refuses with
    the run surface's retriable ``reloading`` contract (same message, same ``503``).
    """


class ResolvedDispatch(NamedTuple):
    """What a dispatched tool name actually runs.

    The base operation, and the arguments of each call of it to decide, as every preset in the chain makes them.
    There is none where the body of the preset dispatched decides the arguments it makes.
    """

    operation: OperationMetadata
    calls: list[dict[str, Any]]


def _assert_capability_decidable(name: str, base: str, registry: Any) -> None:
    """Assert that ``base`` resolving to no projected operation in ``registry`` is an answer, not a mid-rebuild surface.

    Keyed on the registry's own SETTLED flag — no rebuild in flight AND non-empty. A
    reload that holds the process reload gate without touching the operation surface is
    not evidence here and must not refuse a dispatch that resolves fine.
    """
    if registry.settled:
        return
    raise OperationSurfaceUnsettledError(
        f"cannot authorize the dispatch of {name!r}: the operation surface is being rebuilt, so {base!r} "
        f"resolving to no projected operation is no answer yet — {REJECT_MESSAGE}"
    )


def _assert_record_usable(name: str, base: str, registry: Any) -> None:
    """Assert that the record ``registry`` holds for ``base`` is decidable, not a half-rebuilt one.

    A record is usable only once the routers have re-attached its route template and
    method, which happens after the replay puts it back. Read inside that window it
    carries no template, or the PREVIOUS generation's — so present-but-torn takes the same
    retriable refusal as absent.
    """
    if registry.settled:
        return
    raise OperationSurfaceUnsettledError(
        f"cannot authorize the dispatch of {name!r}: the operation surface is being rebuilt, so the registry's "
        f"record for {base!r} may not yet carry the route this dispatch targets — {REJECT_MESSAGE}"
    )


async def _base_calls(
    name: str, arguments: dict[str, Any], *, tools: Any | None, preset_manager: Any | None, deferred: bool
) -> list[dict[str, Any]]:
    """The arguments of each call a dispatch of ``name`` with ``arguments`` makes of the tool it stands on.

    A preset hands on the arguments its live tool makes of its own (``base_arguments``); where they cannot be made,
    what was given with its fixed values over it. A decision converts no file, so an input map reads every file as null
    here, and the preset's run decides again on the arguments it makes. ``deferred`` answers no call for a preset
    straight over a tool: its body decides the arguments it makes there. A branch whose declared references hold calls
    of the tool it extends, each with its arguments, stands for those calls; any other branch, one whose arguments hold
    no such call included, hands on those of its arguments the tool it extends presents.

    Raises :class:`BadRequestError` for arguments off the shape a branch's declaration reads.
    """
    if tools is None:
        return [dict(arguments)]
    if preset_manager is not None and preset_manager.is_registered(name):
        spec = preset_manager.get_spec(name)
        if deferred and tools.base_of(spec.base_tool) == spec.base_tool:
            return []
        preset = await tools.get_tool(name)
        try:
            given = await preset.base_arguments(dict(arguments), converted={})
        except FastMCPError:
            given = {**arguments, **spec.fixed_kwargs}
        calls = [(spec.base_tool, given)]
    elif (base := tools.base_of(name)) != name:
        calls = await _branch_calls(name, base, arguments, tools=tools)
    else:
        return [dict(arguments)]
    return [
        call
        for tool, tool_kwargs in calls
        for call in await _base_calls(tool, tool_kwargs, tools=tools, preset_manager=preset_manager, deferred=False)
    ]


async def _branch_calls(
    name: str, base: str, arguments: dict[str, Any], *, tools: Any
) -> list[tuple[str, dict[str, Any]]]:
    """Each call the branch ``name`` of the tool ``base`` makes of it with ``arguments``: the tool named, its arguments.

    Raises :class:`BadRequestError` for arguments off the shape the branch's declaration reads.
    """
    extractor = tools.tool_refs_extractor(name)
    try:
        refs = [] if extractor is None else list(extractor(dict(arguments)))
    except ValueError as exc:
        raise BadRequestError(f"arguments of {name!r}: {exc}") from exc
    extended = [
        (ref.name, ref.tool_kwargs) for ref in refs if ref.tool_kwargs is not None and tools.base_of(ref.name) == base
    ]
    if extended:
        return extended
    presented = (await tools.get_tool(base)).parameters.get("properties", {})
    return [(base, {key: value for key, value in arguments.items() if key in presented})]


async def resolve_dispatch(
    name: str,
    call_arguments: dict[str, Any],
    *,
    tools: Any | None,
    preset_manager: Any | None,
    registry: Any = None,
    detached: bool = False,
) -> ResolvedDispatch | None:
    """The operation a dispatched tool ``name`` ultimately runs and each call of it to decide, or ``None``.

    ``None`` is returned when the settled base is no projected operation's face.

    Raises :class:`OperationSurfaceUnsettledError` whenever the operation surface is
    mid-rebuild — neither its silence about the base nor a record it does hold is an
    answer there, and reading either as one would leave a projected operation
    unauthorized or key the decision on a route the dispatch is not taking.

    Settles the name through the presets and extension branches over it (:func:`settle_name`), and
    makes no preset's arguments unless the settled base is a projected operation's face.

    The decision keys on what the dispatch actually fires, so a preset's arguments are the ones its live
    tool makes, a path parameter only the preset supplies among them. ``tools`` is the live tool surface.
    ``detached`` is a dispatch that runs later than this decision, whose every call is answered now; otherwise
    a preset called by name is decided in its body, on the arguments it makes there, and no call is answered for it.
    """
    reg = registry if registry is not None else operation_registry
    settled = settle_name(name, presets=preset_manager, branches=tools)
    operation = reg.projected_face(settled)
    if operation is not None:
        _assert_record_usable(name, settled, reg)
        calls = await _base_calls(
            name, call_arguments, tools=tools, preset_manager=preset_manager, deferred=not detached
        )
        return ResolvedDispatch(operation, calls)
    _assert_capability_decidable(name, settled, reg)
    return None
