"""Project the operation surface into MCP tools.

At startup (after manifest load) and on every reload this iterates the
:class:`OperationRegistry` and registers each SURVIVING operation as a
first-class tool through the normal tool binding, so extensions wrap it, presets
bake over it, and ``tai tools run`` / agents dispatch it. Each tool
is the operation's face, named by its declared ``tool_name`` where it gives one, else by
the operation's name, its arguments the operation's own.
Curation is by ``api_tools`` only (``enabled`` / ``include`` / ``exclude`` /
``expose_destructive``), whose names are the faces'; it is registered ``force=True`` so
the per-module ``tools[]`` gate never double-filters a projected tool. The manifest's
``user_tools`` is a list kept and shown, and keeps no tool from anyone.

An operation is a tool only where the generation being built serves its route: the tool is a
face of that route, decided under the route's own permission, so an operation whose router the
deployment does not mount is not projected, even when named in ``include``. The faces projected
are recorded on the operation generation they are built from.

Two exclusion tiers guard the surface:

* **Tier 1 — hardcoded, never projectable.** A meta-executor (``run_tool`` — a
  "run any tool by name" operation) is a universal authz bypass; a caller-context
  op (``get_me`` — its params are the caller's OWN edge-derived identity) would be
  an identity spoof if a caller supplied those params itself. Both are skipped
  unconditionally, even when named in ``include``, with a loud log.
* **Tier 2 — configurable default-exclude.** An authority-changing operation
  (one of the access-control feature, the backup-import op, ``update_manifest``, …) is
  off the default surface but projectable via an explicit ``api_tools.include``.

Both tiers are read from the operation's own declaration, not from its route.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from mcp.types import ToolAnnotations
from tai42_contract.tools import TOOL_META_PAUSES, TOOL_META_RUN_KIND

from tai42_skeleton.app.reload_gate import REJECT_MESSAGE, reload_gate
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.writer_exit import WriterExitScope, writer_exit_scope
from tai42_skeleton.manifest.curated_operation import CuratedOperation, KeptOut
from tai42_skeleton.operations.registry import OperationRegistry, operation_registry

if TYPE_CHECKING:
    from collections.abc import Collection

    from tai42_contract.manifest import ApiToolsConfig

    from tai42_skeleton.app.route_registry.registry import RouteRegistry
    from tai42_skeleton.operations.registry import OperationMetadata

logger = logging.getLogger(__name__)

# Tier 1: names hardcode-blocked from projection regardless of config. A
# meta-executor is also caught by the ``meta_executor`` metadata flag; this named
# set is the belt-and-braces default so the invariant holds even for an operation
# whose author forgets the flag.
TIER1_META_EXECUTORS: frozenset[str] = frozenset({"run_tool"})

# Tier 2: the access-control administration feature, its reads included, is tier 2 as a whole, by
# the feature tag its operations declare. An authority-changing operation of any other feature
# declares the ``authority_changing`` metadata flag.
TIER2_FEATURE_TAG = "access-control"


def _tier1_reason(op: OperationMetadata) -> str | None:
    """The reason ``op`` is hardcode-blocked from projection, or ``None`` if it is not.

    Named so the block log states WHY: a meta-executor is a universal authz bypass; a
    caller-context op takes the caller's OWN edge-derived identity as params, which an
    MCP caller would supply itself to spoof another principal.
    """
    if op.meta_executor or op.name in TIER1_META_EXECUTORS:
        return "meta-executor"
    if op.caller_context:
        return "caller-context identity op"
    return None


def is_tier1(op: OperationMetadata) -> bool:
    """Whether ``op`` is hardcode-blocked from projection (never projectable)."""
    return _tier1_reason(op) is not None


def is_tier2(op: OperationMetadata) -> bool:
    """Whether ``op`` is default-excluded (authority-changing; includable)."""
    return op.authority_changing or TIER2_FEATURE_TAG in op.tags


async def _settle_writer_exit(exits: WriterExitScope) -> None:
    """Run the writer's own exit a projected call's change owes, once the call returned or raised.

    A failed exit is logged at ERROR and never raised into the call's answer: the operation's
    change already landed, and its own answer (the payload, or the error) is the one the caller
    reads.
    """
    try:
        await exits.settle()
    except Exception:
        logger.exception("writer exit: the writer's own restart after a projected call failed")


def _make_tool(op: OperationMetadata) -> Callable[..., Awaitable[object]]:
    """A projected-tool wrapper carrying ``op``'s flat typed signature.

    It honors the reload gate on the tool edge (a reload-gated op racing a
    registry teardown raises the same retriable rejection its route answers), holds
    the worker's exit from before a ``holds_writer_exit`` operation runs (one on a
    worker that decided to leave raises the leaving error before anything of it
    runs, as its route answers the leaving ``503``) and maps the operation's
    declared errors to loud ``ToolError``s carrying the same message. The success
    payload is the operation's own value — no ``{"data": …}`` envelope (that is the
    HTTP-edge concern only).
    """
    import inspect

    from fastmcp.exceptions import ToolError

    # Imported here: the tools package's init reaches the connector resolver, which imports this package.
    from tai42_skeleton.tools.tool_errors import refusals_as_tool_errors

    func = op.func

    async def projected(**kwargs: Any) -> object:
        if op.reload_gated and reload_gate.reloading:
            raise ToolError(REJECT_MESSAGE)
        # Every tool door flows through here — MCP, ``tai tools run``, an agent, a preset, a hook,
        # and a schedule or a submit run inside a backend job — so the writer's own exit a change
        # under this call owes (its recycle roll converged with the writer needing its own restart)
        # is settled here, once the operation returned or raised and before the call answers: no
        # door's loop is relied on to run it later. The exit is the worker's graceful stop, whose
        # drain lets the in-flight reply ship (HTTP, MCP) or the in-flight call return (an
        # in-process door) before the process ends. A call under a bound (a backend job, an armed
        # turn budget) owes none: its change handed the whole roll, the writer's exit included, to
        # its member. A call cancelled before it settled abandons the exit, ERROR-logged.
        with writer_exit_scope() as exits:
            try:
                with refusals_as_tool_errors():
                    if op.holds_writer_exit:
                        from tai42_skeleton.app import instance

                        exits.hold_exit(instance.app.bus, op.summary)
                    result = await func(**kwargs)
            except Exception:
                await _settle_writer_exit(exits)
                raise
            await _settle_writer_exit(exits)
            return result

    # ``eval_str=True`` resolves string annotations (every operation module carries
    # ``from __future__ import annotations``, so its annotations are strings) against
    # the operation FUNCTION's own module globals — the wrapper lives in this module,
    # whose namespace lacks the operation's imported types (e.g. ``ExtensionElement``),
    # so the tool schema fastmcp builds from the flat signature would otherwise fail
    # to resolve them.
    projected.__name__ = op.face_name
    projected.__qualname__ = op.face_name
    # The tool's description is the operation's own docstring, falling back to its
    # declared ``summary`` — always present — so a projected tool is never
    # description-less (a client-tool conversion rejects a tool with neither).
    projected.__doc__ = func.__doc__ or op.summary
    projected.__signature__ = inspect.signature(func, eval_str=True)  # type: ignore[attr-defined]
    projected.__annotations__ = inspect.get_annotations(func, eval_str=True)
    return projected


def refuse_curation_naming_no_face(config: ApiToolsConfig, faces: Collection[str]) -> None:
    """Raise ``ValueError`` when ``config.include`` or ``config.exclude`` holds a name that is none of ``faces``.

    ``include`` is judged first. A refused name is told by its place alone: an ``!ENV`` marker may have given it.
    """
    known = frozenset(faces)
    for curation, names in (("include", config.include), ("exclude", config.exclude)):
        unknown = [f"api_tools.{curation}.{index}" for index, name in enumerate(names) if name not in known]
        if unknown:
            raise ValueError(
                f"{', '.join(unknown)}: no operation face has this name; the operations' faces are {sorted(known)!r}"
            )


def _withheld_reason(op: OperationMetadata, config: ApiToolsConfig) -> KeptOut | None:
    """What keeps ``op`` off the tool surface under ``config``, or ``None`` if nothing of ``config`` does."""
    tier1 = _tier1_reason(op)
    if tier1 is not None:
        return KeptOut(f"the tool is a hardcode-blocked {tier1} (tier 1)", None)
    if not config.enabled:
        return KeptOut("the tool is an operation's and api_tools.enabled is false", "set api_tools.enabled to true")
    if op.face_name in config.exclude:
        return KeptOut("the tool is on the exclude list of api_tools", "take it off that list")
    if op.face_name in config.include:
        return None
    if is_tier2(op):
        return KeptOut(
            "the tool is authority-changing (tier 2) and is off the default surface", "add it to api_tools.include"
        )
    if op.destructive and not config.expose_destructive:
        return KeptOut(
            "the tool is destructive and api_tools.expose_destructive is false",
            "set api_tools.expose_destructive to true, add it to api_tools.include",
        )
    return None


def curated_operation(name: str, config: ApiToolsConfig, registry: OperationRegistry) -> CuratedOperation | None:
    """What ``config`` makes of the committed operation whose face is ``name``, ``None`` where no operation has it.

    Whether the operation's route is served is not judged.
    """
    op = next((op for op in registry.all() if op.face_name == name), None)
    return None if op is None else CuratedOperation(_withheld_reason(op, config))


def _selected_operations(
    registry: OperationRegistry, config: ApiToolsConfig, routes: RouteRegistry
) -> list[OperationMetadata]:
    """The operations to project, given ``config`` and the route generation ``routes`` is building.

    ``include`` and ``exclude`` name faces; the caller has checked both against the staged faces.
    """
    include = set(config.include)
    selected: list[OperationMetadata] = []

    for op in registry.all_staged():
        face = op.face_name
        reason = _tier1_reason(op)
        if reason is not None:
            # Never projectable — not even when named in include.
            if face in include:
                logger.warning(
                    "operations projection: %r is a hardcode-blocked %s (tier 1) and is NOT "
                    "projected despite appearing in api_tools.include",
                    face,
                    reason,
                )
            continue
        if not routes.pending_serves_operation(op.name):
            if face in include:
                logger.warning(
                    "operations projection: %r is NOT projected despite appearing in api_tools.include: "
                    "its route is not served; mount the router that serves it",
                    face,
                )
            else:
                logger.info("operations projection: %r is not projected: its route is not served", face)
            continue
        withheld = _withheld_reason(op, config)
        if withheld is not None:
            logger.info("operations projection: %r is not projected: %s", face, withheld.cause)
            continue
        selected.append(op)

    return selected


def _face_meta(op: OperationMetadata) -> dict[str, Any] | None:
    """The tool face's ``meta``: the operation's declared run kind and whether it pauses, ``None`` where neither."""
    meta: dict[str, Any] = {}
    if op.run_kind is not None:
        meta[TOOL_META_RUN_KIND] = op.run_kind
    if op.pauses:
        meta[TOOL_META_PAUSES] = True
    return meta or None


def project_operations(
    app: Any,
    config: ApiToolsConfig,
    *,
    registry: OperationRegistry | None = None,
    routes: RouteRegistry | None = None,
) -> list[str]:
    """Register every surviving operation as an MCP tool under its face name; return the projected names.

    ``config`` is the manifest's ``api_tools`` block. Its ``include`` and ``exclude`` are
    checked against the staged faces whatever ``enabled`` says — a manifest that curates a
    nonexistent op fails boot rather than silently doing nothing; the write gate runs the
    same rule before a manifest persists. With ``enabled=False`` nothing is projected.
    An operation whose route the generation ``routes`` is building does not serve is not projected.
    Each projected tool is bound ``force=True`` (so ``api_tools`` is the only gate),
    carries a ``destructiveHint`` annotation for a destructive op, and is logged. The
    projected faces are recorded on the generation ``registry`` builds.
    """
    reg = registry if registry is not None else operation_registry
    route_reg = routes if routes is not None else route_registry

    # The hardcoded tier-1 block is always enforced and always logged — even when
    # projection is disabled — so the invariant "run_tool is never a tool" is
    # visible in every boot log. Reads the STAGED generation so a build projects the
    # operations it is assembling, not the live epoch's.
    for op in reg.all_staged():
        reason = _tier1_reason(op)
        if reason is not None:
            logger.info(
                "operations projection: %r is hardcode-blocked from the MCP surface (tier 1 %s)",
                op.name,
                reason,
            )

    refuse_curation_naming_no_face(config, reg.face_names_staged())

    if not config.enabled:
        reg.record_projected(())
        logger.info("operations projection: api_tools.enabled is false — no operations projected")
        return []

    selected = _selected_operations(reg, config, route_reg)

    projected_names: list[str] = []
    for op in selected:
        annotations = ToolAnnotations(destructiveHint=True) if op.destructive else None
        app.tools.tool(
            force=True,
            name=op.face_name,
            tags=set(op.tags),
            annotations=annotations,
            meta=_face_meta(op),
            tool_refs=op.tool_refs,
        )(_make_tool(op))
        projected_names.append(op.face_name)
    reg.record_projected(projected_names)

    if projected_names:
        logger.info("operations projection: projected %d tool(s): %s", len(projected_names), sorted(projected_names))
    else:
        logger.info("operations projection: no operations projected")
    return projected_names
