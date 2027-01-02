"""Tool-surface operations — ``/api/tools*`` and ``/api/run-tool``, plus live tool management.

Also exposes the live app-management tools (run, reload, and remove a tool).

Reads:

* ``list_tools`` — the sorted registered tool names.
* ``tool_tags`` — the per-tool description, native tags, visibility, badges and owner.
* ``tool_schema`` — one tool's input/output/description (unknown name → 404).
* ``tools_schema`` — the same schema view for every tool, keyed by name.

Each read answers the tools in the caller's reach at the tool gate; a tool out of it is answered
as one not registered.

Mutations:

* ``run_tool`` — execute an arbitrary registered tool with REAL side effects, on THIS
  worker only. A "run any tool by name" META-EXECUTOR: hardcode-blocked from the MCP
  surface (``meta_executor=True``, tier 1) and admin-fenced at the HTTP edge; it is
  reachable only as the route + ``tai tools run`` CLI + internal dispatch. Its argument
  is ``tool_name`` (the route's request-model shape).
* ``reload_tool`` — re-register one app tool from its stored definition.
* ``remove_tool`` — remove one app tool from the live registry.

``reload_tool`` / ``remove_tool`` mutate the live registry, so each is applied on this
worker and then broadcast to the fleet over the bus. All three are ``destructive`` and
honor the reload gate.

What each ``run_tool`` branch records: the three 500 branches — an
:class:`~tai42_skeleton.tools.binding.errors.UnknownToolError` naming a DIFFERENT tool than the
one asked for (a dispatch failure inside the running tool's own body), a
:class:`~tai42_contract.interactions.RunTerminalFailed` (a driver's FAILED terminal,
whose opaque outcome this admin-fenced door delivers WHOLE to its caller as DATA under the
``outcome`` field of the 500 — never reading a key inside it — while RECORDING a capped
detail via :func:`~tai42_skeleton.interactions.terminal_failure.failed_outcome_detail`; an
outcome holding a lone surrogate or nested past the deepest answer instead becomes a 502 naming
the tool and the offending JSON path, the same named refusal as an un-encodable result), and any
other raise during execution — emit ``logger.exception`` (ERROR,
with the caught exception's traceback); the last falls back to the exception's CLASS name
when the message is empty, so the envelope always names something. The 404 for a tool that
resolved at lookup and then did not resolve at dispatch emits a ``logger.warning``, so an
anomaly answered as a plain 404 still leaves a server record. Four branches are silent: the 404
for a name that never resolved at all (a caller's own typo, which the response answers), the 400
for arguments the tool asked for refuses before it runs (the caller's input too),
the typed-``OperationError`` passthrough (the tool's own answer, delivered to the caller
intact — a projected operation's ``ToolError`` raised from one answers that typed error, so a
leaving ``503`` or a landed change's owed completion keeps its status and body, and a ``ToolError``
of a refusal's kind answers that kind's status), and a RESOLVE that fails for
anything OTHER than an unknown tool — that raise leaves the door untouched, neither enveloped
nor logged, so a registry that cannot answer surfaces as itself.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from tai42_contract.app import tai42_app
from tai42_contract.backend import SCHEDULE_BRANCH_SUFFIX
from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import CompletionOwedError, OperationError, UnavailableError
from tai42_contract.interactions import RunAnswer, RunResultAnswer, RunTerminalFailed
from tai42_contract.retry import RetryLevel, ToolRetry
from tai42_contract.secrets import unwrap_secrets
from tai42_contract.states import StateSubject
from tai42_contract.states.errors import StatePendingSaveFailedError, StatePendingSaveTimeoutError
from tai42_contract.tools import TOOL_META_BADGES, TOOL_META_HIDDEN, UndeclaredPauseError
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.app.bus.ops import ReloadTool, RemoveTool
from tai42_skeleton.app.lifecycle.errors import UnknownToolKindError
from tai42_skeleton.app.writer_exit import WorkerLeavingError
from tai42_skeleton.interactions.declined_submit import declined_submit_text
from tai42_skeleton.interactions.terminal_failure import FAILED_TERMINAL_MESSAGE, failed_outcome_detail
from tai42_skeleton.operations._broadcast import broadcast
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    PermissionDeniedError,
    UpstreamError,
)
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.shared import StringListResponse
from tai42_skeleton.operations.response_models.tools import (
    RunAnswerResponse,
    ToolSchemaView,
    ToolsSchemaMap,
    ToolTagListResponse,
)
from tai42_skeleton.operations.tool_call_fields import ToolCallFields
from tai42_skeleton.states import api_context
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.run_value import ToolResultEncodingError
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError, typed_answer

if TYPE_CHECKING:
    from fastmcp.tools import Tool
    from tai42_contract.interactions import VisitOutcome

#: The tools family's door: the tool run and tool submit routes.
API_TOOLS_DOOR = DoorDeclaration(
    name="api:tools",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run", "tool-submit", "model-call"),
    studio_page="tools",
    owner=__name__,
)

logger = logging.getLogger(__name__)


class RunToolRequest(ToolCallFields):
    """A synchronous tool-run request: the ``tool_name``, its ``arguments``, an optional subject and a retry choice.

    Mirrors the shape ``read_tool_call`` enforces at runtime.

    ``subject`` names the addressed subject this run's async parks index under (the door
    deposits it as the run's ``StateContext``); a run whose tool never parks ignores it.
    """

    subject: StateSubject | None = Field(
        default=None, description="The addressed subject an async park of this run indexes under."
    )
    retry: ToolRetry = RetryLevel.NEVER_REACHED


class ToolReloadRequest(BaseModel):
    """Re-register or remove one app tool by ``kind`` and ``name``.

    Optionally restricting the fleet fan-out to specific ``targets``.
    """

    kind: str = Field(min_length=1, description='The tool kind (e.g. "preset").')
    name: str = Field(min_length=1, description="The tool name.")
    targets: list[str] | None = Field(default=None, description="Workers to restrict the fan-out to.")


def _tool_schema(tool: Tool) -> dict[str, object]:
    """The input/output/description view of a single tool."""
    return {
        "input": tool.parameters,
        "output": tool.output_schema,
        "description": tool.description,
    }


async def _tools_in_reach() -> dict[str, Tool]:
    """The registered tools the caller's reach admits at the tool gate, by name."""
    from tai42_skeleton.app import instance
    from tai42_skeleton.tools.dispatch_gate import tools_in_reach

    tools = await tai42_app.tools.get_tools()
    reached = await tools_in_reach(instance.app, tools)
    return {name: tool for name, tool in tools.items() if name in reached}


@operation(
    summary="List the names of the tools the caller can reach", tags=["tools"], response_model=StringListResponse
)
async def list_tools() -> list[str]:
    """The sorted registered tool names the caller's reach admits at the tool gate."""
    return sorted(await _tools_in_reach())


@operation(
    summary="List each tool's description, native tags, declared visibility, and badges",
    tags=["tools"],
    response_model=ToolTagListResponse,
)
async def tool_tags() -> list[dict]:
    """The per-tool description and native ``tags`` plus the plugin-declared visibility and capability badges.

    One ``{name, description, tags, hidden, badges, schedulable, owner}`` entry per tool in the caller's reach,
    ``tags`` and ``badges`` each sorted for a stable wire order. ``description`` is the tool's own declared description
    (null when it declares none). ``hidden`` is the tool's OWN declaration, read from the
    FastMCP ``meta`` under ``TOOL_META_HIDDEN`` (a tool that never declared it is
    not hidden); ``badges`` is likewise the tool's OWN declared INFORMATIONAL capability badges,
    read from ``meta`` under ``TOOL_META_BADGES`` (a tool that declared none carries an empty list).
    The tool_meta overlay's tri-state override and its own badge set are merged on top
    client-side; this read exposes only the declaration. ``schedulable`` is whether the tool's
    ``<name>_schedule_task`` vehicle is in the caller's reach, so a client never spells the suffix. ``owner`` is
    the owner of the preset or the custom connector behind the tool, or behind the tool it is a branch of; null
    for a tool nobody owns. A tool whose record was deleted during the read is left out. Additive to
    the flat names contract; a tool with no tags carries an empty list.
    """
    from tai42_skeleton.operations.owned_tools import records_behind

    tools = await _tools_in_reach()
    behind = await records_behind(tools)
    owners = {name: record.owner for name, record in behind.items() if record is not None}
    gone = behind.keys() - owners.keys()
    return [
        {
            "name": name,
            "description": tool.description,
            "tags": sorted(tool.tags),
            "hidden": (tool.meta or {}).get(TOOL_META_HIDDEN) is True,
            "badges": sorted((tool.meta or {}).get(TOOL_META_BADGES) or []),
            "schedulable": f"{name}{SCHEDULE_BRANCH_SUFFIX}" in tools,
            "owner": owners.get(name),
        }
        for name, tool in sorted(tools.items())
        if name not in gone
    ]


@operation(
    summary="Get one tool's input/output schema",
    tags=["tools"],
    errors=[NotFoundError],
    response_model=ToolSchemaView,
)
async def tool_schema(tool_name: str) -> dict:
    """One tool's input/output/description view; a name not registered, or out of the caller's reach, is a 404."""
    from tai42_skeleton.app import instance
    from tai42_skeleton.tools.dispatch_gate import tools_in_reach

    tool = (await tai42_app.tools.get_tools()).get(tool_name)
    if tool is None or tool_name not in await tools_in_reach(instance.app, [tool_name]):
        raise NotFoundError(f"Tool {tool_name!r} not registered")
    return _tool_schema(tool)


@operation(summary="Get the input/output schema of every tool", tags=["tools"], response_model=ToolsSchemaMap)
async def tools_schema() -> dict:
    """The input/output/description view of every tool in the caller's reach, keyed by name."""
    tools = await _tools_in_reach()
    # A schema view needs no callable body, so every tool in the caller's reach has its schema
    # served here — identical to the per-tool route, which 404s a name not registered or out of
    # the caller's reach. A tool whose ``fn`` is ``None`` is a registry-health signal (a
    # registered name with no backing implementation), so it is logged once per response,
    # never silently dropped.
    missing_impl = [name for name, tool in tools.items() if getattr(tool, "fn", None) is None]
    if missing_impl:
        logger.warning(
            "tools-schema: %d registered tool(s) have no implementation: %s", len(missing_impl), missing_impl
        )
    return {name: _tool_schema(tool) for name, tool in tools.items()}


def _run_tool_return(outcome: VisitOutcome) -> RunAnswer:
    """The synchronous door's body for a visit outcome: the run answer, discriminated on ``kind``.

    A finished run's value has its wrapped secrets revealed here for the one live caller; every
    other kind is the shared run answer (the caller ask entries and the sentinel, the sentinel, or
    nothing), which reveals no secret — only this door does.
    """
    if outcome.kind == "result":
        return RunResultAnswer(result=unwrap_secrets(outcome.result))
    return tai42_app.interactions.run_answer(outcome)


@operation(
    summary="Run a registered tool synchronously",
    tags=["tools"],
    destructive=True,
    reload_gated=True,
    meta_executor=True,
    errors=[
        BadRequestError,
        NotFoundError,
        PermissionDeniedError,
        ConflictError,
        UpstreamError,
        UnavailableError,
        WorkerLeavingError,
        CompletionOwedError,
        NotSupportedError,
        OperationFailedError,
        *USE_ERRORS,
    ],
    request_model=RunToolRequest,
    response_model=RunAnswerResponse,
)
async def run_tool(
    tool_name: str,
    arguments: dict[str, object],
    subject: StateSubject | None = None,
    retry: ToolRetry = RetryLevel.NEVER_REACHED,
) -> RunAnswer:
    """Execute an arbitrary registered tool with REAL side effects.

    Reaching this route is full-execution privilege — the Studio key runs any
    registered tool. Per-tool scoped keys are not supported.

    Under the execution identity the HTTP guard bound for the request, the dispatch ALSO
    takes the per-call execution decision the fire seam runs (an AND-gate over this
    route's own authz — it can only deny more, never less), and a connector-backed
    tool resolves its managed credential exactly as a fire would. Both are
    fire-parity, not new privilege.

    The tool starts through the shared :func:`~tai42_skeleton.interactions.visit.visit`, under
    the :class:`StateContext` the caller's named ``subject`` deposits under the door the request
    entered through: a tool
    whose async ask parks then indexes under that subject and answers ``asks``/``parked`` rather
    than raising. A tool that never parks answers ``result`` carrying its value. ``retry`` is the
    choice the call is made at.

    A dispatch naming a preset is a use of the preset, which the dispatch seam asks of the one
    ownership check before anything runs: a disabled preset, or one out of the caller's reach,
    answers ``404 unknown tool: <name>``.
    """
    # Resolve the name first: an unknown tool is a loud 404 (matching the schema route),
    # told apart from a tool that raises DURING execution. Only the unknown-tool error is
    # dressed up here — any other failure of the RESOLVE itself propagates untouched, so a
    # registry that cannot answer surfaces as itself rather than as a verdict about the
    # tool. In the DISPATCH phase below every raise is enveloped instead: a structured 500
    # carrying the caught error (unless it is a typed operation error, or a projected
    # ``ToolError`` raised from one or of a refusal's kind), never an opaque "Internal Server Error".
    try:
        await tai42_app.tools.get_tool(tool_name)
    except UnknownToolError as exc:
        # A lookup raises for exactly the name it was asked, so no name check is needed.
        raise NotFoundError(f"unknown tool: {tool_name}") from exc

    with api_context.live_door_scope(api_context.entered_door(), subject, attribute=True):
        try:
            # This envelope serves ONLY the live synchronous caller (a background submit
            # runs through ``submit_run``/``_supervise``, never this line), so a wrapped
            # secret in the result is revealed here for the one door that hands the caller
            # the real value; every recorder masks its own copy instead.
            outcome = await tai42_app.interactions.visit(
                target_name=tool_name,
                cancel=[],
                resume=[],
                start=lambda extras: tai42_app.tools.run_tool(
                    tool_name, arguments, offload_sync=True, extras=extras, retry=retry
                ),
                extras={},
                receives_outcome=True,
            )
            return _run_tool_return(outcome)
        except Exception as exc:
            # A typed operation error is the tool's own answer (e.g. a PermissionDeniedError 403);
            # flattening it into ``OperationFailedError`` would report a refusal as a crash. A bare
            # raise keeps that error's own cause and traceback.
            answer = typed_answer(exc)
            if answer is not None:
                raise answer  # noqa: B904 - ``from`` would overwrite the cause the tool's own error carries to the run's recorder
            raise _dispatch_failure(tool_name, exc) from exc


def _dispatch_failure(tool_name: str, exc: Exception) -> OperationError:
    """The run-tool door's typed answer for a raise during the dispatch phase.

    Called from inside the ``except`` block, so its ``logger.exception`` records carry the
    caught traceback. Every branch returns the error the door raises ``from exc``.
    """
    if isinstance(exc, ToolResultEncodingError):
        # The tool ran but produced output a door cannot write as JSON (a lone UTF-16 surrogate,
        # an object with no JSON form, a nesting past the deepest answer). That is the tool's
        # OUTPUT at fault, not the caller's request (never a 4xx) and not an unexpected server bug
        # (never the 500 the wire encode would otherwise trigger): a 502 naming the tool and the
        # offending JSON path.
        logger.warning("run-tool: %r produced a result that cannot be JSON-encoded at %s", tool_name, exc.json_path)
        return _unencodable_output(exc)
    if isinstance(exc, UnknownToolError):
        # Discriminate by NAME: the requested tool vanishing between lookup and dispatch
        # (a concurrent reload) is still a 404, warned because the caller sees only a
        # plain 404; a DIFFERENT tool failing to resolve is a raise DURING execution and
        # takes the structured-500 path, never the requested tool's 404.
        if exc.tool_name == tool_name:
            logger.warning("run-tool: %r resolved at lookup but did not resolve at dispatch; answering 404", tool_name)
            return NotFoundError(f"unknown tool: {tool_name}")
        logger.exception("run-tool %r raised unknown-tool %r during execution", tool_name, exc.tool_name)
        return OperationFailedError(error_text(exc))
    if isinstance(exc, ToolArgumentsRefusedError) and exc.tool_name == tool_name:
        # The caller's own input; the arguments another tool refuses inside the run are the run's failure.
        return BadRequestError(error_text(exc))
    if isinstance(exc, RunTerminalFailed):
        return _terminal_failure(tool_name, exc)
    if isinstance(exc, UndeclaredPauseError):
        # The tool ran and parked without declaring that it can pause: the deployment's
        # registration lacks the capability declaration this call needs, not an execution
        # failure. The dispatch scope already recorded the run's ``error``.
        return NotSupportedError(error_text(exc), extra={"tool": exc.tool})
    if isinstance(exc, (StatePendingSaveFailedError, StatePendingSaveTimeoutError)):
        # A subject of the run has a pending save (at the run entry, or a read inside the run).
        return _pending_save_refusal(exc)
    declined = declined_submit_text(exc)
    if declined is None:
        logger.exception("run-tool %r raised during execution", tool_name)
    else:
        logger.error("run-tool %r raised during execution: %s", tool_name, declined)
    return OperationFailedError(error_text(exc))


def _terminal_failure(tool_name: str, exc: RunTerminalFailed) -> OperationError:
    """The run-tool door's answer for a driver's FAILED terminal, delivering its outcome WHOLE.

    A driver's FAILED terminal RAISES this carrying the failed outcome WHOLE (never a
    returned status-keyed value) — the live receiver this door started owns the failure.
    This admin-fenced door is the one privileged live caller that delivers the opaque
    payload WHOLE to its caller: not a capped repr in the message (which would truncate a
    real graceful surface past the record cap), but the payload itself as DATA under the
    contract's generic ``outcome`` field, so the adapter answers ``{"error": <plain
    message>, "outcome": <the payload>}`` — never reading a key inside it. The SERVER-SIDE
    record keeps the capped detail: the 200 cap stays for what is logged, only the caller
    delivery is whole.
    """
    detail = failed_outcome_detail(exc.outcome)
    logger.exception("run-tool %r failed on a terminal: %s", tool_name, detail)
    # The contract guarantees the outcome is a plain JSON-serializable mapping; two things a door
    # still cannot write are a lone UTF-16 surrogate (json.dumps passes it, the utf-8 wire encode
    # does not) and a nesting past the deepest answer, an outcome that holds itself included. Such
    # an outcome is a bad tool output: refuse it LOUDLY through the SAME named path as an
    # un-encodable result — a 502 naming the tool and the offending JSON path — never stringified
    # past the encoder into the delivered body (which would re-introduce the transport 500 the
    # guard exists to stop).
    refusal = api_context.unencodable_outcome(tool_name, exc.outcome)
    if refusal is not None:
        return _unencodable_output(refusal)
    return OperationFailedError(FAILED_TERMINAL_MESSAGE, extra={"outcome": exc.outcome})


def _unencodable_output(exc: ToolResultEncodingError) -> UpstreamError:
    """The 502 for tool output a door cannot write as JSON, naming the tool and the offending JSON path."""
    return UpstreamError(error_text(exc), extra={"tool": exc.tool_name, "path": exc.json_path})


def _pending_save_refusal(exc: StatePendingSaveFailedError | StatePendingSaveTimeoutError) -> OperationError:
    """The run-tool door's answer for a subject's pending save, naming it.

    A save held by a failed one is a conflict the operator resolves (retry or discard); a save
    that did not finish within the drain timeout is unavailable (retry later).
    """
    if isinstance(exc, StatePendingSaveFailedError):
        return ConflictError(error_text(exc), extra=exc.extra)
    return UnavailableError(error_text(exc), extra=exc.extra)


async def _reload_or_refuse(kind: str, action: str, name: str) -> dict[str, Any]:
    """This worker's tool ``action``; a kind with no reloader is the caller's error."""
    try:
        return await tai42_app.admin.run_tool_reload(kind, action, name)
    except UnknownToolKindError as exc:
        raise BadRequestError(str(exc)) from exc


@operation(
    summary="Reload one app tool from its stored definition",
    tags=["tools"],
    destructive=True,
    reload_gated=True,
    request_model=ToolReloadRequest,
    response_model=FleetResult,
    errors=[BadRequestError],
)
async def reload_tool(kind: str, name: str, targets: list[str] | None = None) -> Any:
    """Re-register one app tool (e.g. kind "preset") from its current stored definition.

    Applied on this worker and broadcast to the fleet (all workers, or only
    ``targets``); each worker re-reads the definition itself, so the op carries only
    the kind and name. The response embeds the per-worker fleet report.
    """
    return await broadcast(
        ReloadTool(op="reload_tool", kind=kind, name=name),
        targets,
        lambda: _reload_or_refuse(kind, "reload", name),
    )


@operation(
    summary="Remove one app tool from the live registry",
    tags=["tools"],
    destructive=True,
    reload_gated=True,
    request_model=ToolReloadRequest,
    response_model=FleetResult,
    errors=[BadRequestError],
)
async def remove_tool(kind: str, name: str, targets: list[str] | None = None) -> Any:
    """Remove one app tool (e.g. kind "preset") from the live registry.

    Applied on this worker and broadcast to the fleet (all workers, or only
    ``targets``); the response embeds the per-worker fleet report.
    """
    return await broadcast(
        RemoveTool(op="remove_tool", kind=kind, name=name),
        targets,
        lambda: _reload_or_refuse(kind, "remove", name),
    )
