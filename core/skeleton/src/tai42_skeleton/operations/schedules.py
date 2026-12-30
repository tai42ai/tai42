"""Scheduling operations — a thin skin over the run-tool seam, reporting honestly when no backend is installed.

Availability is detected at CALL time, never probed at import: list/create/delete
pre-check that an installed backend registers the contract's marker tools (``SCHEDULE_MARKER_TOOLS``) and
raise :class:`NotSupportedError` (501) when it does not. ``server_datetime`` dispatches
no tool at all — it reads the platform's own clock (:func:`~tai42_skeleton.tools.time.server_time`),
so it needs no backend and answers unconditionally. An unknown caller-named tool on
create is a :class:`BadRequestError` (400) instead, from the write doors' reference check.

List/create/delete each dispatch a NAMED inner tool and wrap that dispatch identically:

* an :class:`~tai42_skeleton.tools.binding.UnknownToolError` naming the tool the door
  itself asked for is that tool's absence — the door's own verdict (501 for
  list/delete, 400 for create);
* an ``UnknownToolError`` naming a DIFFERENT tool escaped the running tool's own body —
  a structured :class:`OperationFailedError` (500);
* a typed :class:`OperationError` (most sharply ``PermissionDeniedError``) passes through as
  the answer it already is; on create, which runs any tool once, so do the dispatch gate's
  typed refusal of a DIFFERENT tool and the typed error a tool error was raised from;
* any other exception becomes a structured ``OperationFailedError`` (500), never an opaque
  "Internal Server Error".

Only list's and delete's absent-marker-tool branch logs (``logger.warning``): the
marker passed the presence pre-check moments earlier, so failing to resolve at dispatch
is an ANOMALY worth a trace, and the caller sees only a plain 501. create's 400 stays
silent — an unregistered caller-named tool is steady-state/ordinary, and logging it would
repeat every request. Both 500 branches always ``logger.exception``.

``UnavailableError`` (503) on every tool-dispatching door (list/create/delete): the
tool-dispatch seam — and for create, ``authorize_submitted_tool`` — refuses mid-rebuild
with the retriable ``OperationSurfaceUnsettledError``. ``server_datetime`` dispatches no
tool, so it has no such 503.

These doors are authed but NOT admin-fenced: an UNTYPED failure's exception text never
reaches the caller (it can carry internal detail, e.g. a dialled host:port) and stays
server-side in the log — the caller gets only the exception CLASS. A typed
``OperationError`` is the deliberate exception: the tool raised it AS the client-facing
answer, so its message passes through untouched. The inner tool NAME on a mismatched
``UnknownToolError`` IS reported — it is always a registry identifier (never free text
from the caught exception, never third-party data), so naming it is a bounded, accepted
disclosure. The admin-fenced ``run_tool`` door keeps the full error message; these
doors do not.

The resolved dispatch target's authorization is decided at schedule CREATION, run
through the full tool-edge decision against the live submitter (a fenced/secret target
is admin-only); each recurring fire runs as the schedule's ``runs_as`` key (the
deployment's own identity with access control off), whose live grants every tool call
of the fire is decided against.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from typing import Annotated, Any

from pydantic import Field, TypeAdapter, ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.app.responses import OpaqueJson
from tai42_contract.backend import (
    SCHEDULE_BRANCH_SUFFIX,
    SCHEDULE_CADENCE_KEY,
    SCHEDULE_DELETE_TOOL,
    SCHEDULE_EXPORT_TOOL,
    SCHEDULE_EXTENSION,
    SCHEDULE_KIND,
    SCHEDULE_LIST_TOOL,
    SCHEDULE_MARKER_TOOLS,
    SCHEDULE_NAME_KEY,
    SCHEDULE_SHARE_TOOL,
    SCHEDULE_UNSHARE_TOOL,
    ScheduleCadence,
    ScheduleCreate,
    ScheduleListRow,
    ScheduleRecord,
)
from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.errors import OperationError, UnavailableError
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.ownership import OwnerEndedError, OwnerUnboundError, RecordOutOfReachError
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateBinding, StateSubject
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, TemplatedText, expression_annotation
from tai42_contract.tools import tool_call_frame
from tai42_kit.backend import fire_schedule_door
from tai42_kit.model_refusals import refusals_text
from tai42_kit.utils.schedule_export import platform_schedule_export
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_STATE_BINDING_REQUEST_KEY,
    SCHEDULE_SUBJECT_ARG,
    ReservedScheduleKeyError,
    assert_no_reserved_schedule_keys,
    platform_schedule_write,
)

from tai42_skeleton.app import instance
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    PermissionDeniedError,
    operation,
)
from tai42_skeleton.operations._authority import resolve_caller
from tai42_skeleton.operations._submitted_tool_authz import authorize_submitted_tool
from tai42_skeleton.operations.definition_door import definition_door
from tai42_skeleton.operations.ownership_acts import (
    SharedRecordView,
    ShareRequest,
    ShareWith,
)
from tai42_skeleton.operations.record_target import record_media_let_go
from tai42_skeleton.operations.reference_check import RegistryReference
from tai42_skeleton.operations.reference_graph import assert_blob_references_resolve
from tai42_skeleton.operations.response_models.schedules import ScheduleListResponse
from tai42_skeleton.operations.schedule_creation import (
    creator_fingerprint,
    derived_schedule_name,
    dispatch_schedule_creation,
)
from tai42_skeleton.operations.schedule_inputs import create_input_schedule, schedule_held_media, stored_schedule_input
from tai42_skeleton.schedules import check_schedule_definition
from tai42_skeleton.tools.binding import UnknownToolError
from tai42_skeleton.tools.binding_save import binding_save
from tai42_skeleton.tools.time import server_time

logger = logging.getLogger(__name__)

_NO_BACKEND_MESSAGE = "no installed backend exposes scheduling tools"

# The refusals an owner's write of a schedule raises: the backend's tools answer a schedule out
# of the caller's reach as one not stored.
_OWNER_WRITE_ERRORS = (OwnerEndedError, OwnerUnboundError)
_OWNER_ACT_ERRORS = (*_OWNER_WRITE_ERRORS, RecordOutOfReachError)

_SCHEDULE_ROWS: TypeAdapter[list[ScheduleListRow]] = TypeAdapter(list[ScheduleListRow])
_SCHEDULE_RECORDS: TypeAdapter[list[ScheduleRecord]] = TypeAdapter(list[ScheduleRecord])


async def _resolve_schedule_dispatch(
    tool_name: str,
    tool_kwargs: dict[str, Any],
    cadence: ScheduleCadence | None,
    schedule_name: str | None,
    *,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    contract: ParkableDoorMixin | None,
) -> tuple[str, dict[str, Any]]:
    """Resolve the (tool name, arguments) the create door dispatches.

    No cadence dispatches the base tool once with its own arguments. A cadence dispatches the base
    tool's ``<tool_name>_schedule_task`` vehicle (the backend's ``schedule_task`` extension), which must
    be registered, with the schedule's name and the dumped cadence merged over the tool's arguments
    (the schedule keys win on collision). A schedule given no name takes the one derived from what it
    fires, which the subject, the binding and the contract are part of.
    """
    if cadence is None:
        return tool_name, {**tool_kwargs}
    branch_name = f"{tool_name}{SCHEDULE_BRANCH_SUFFIX}"
    if not await tai42_app.tools.has_tool(branch_name):
        raise NotFoundError(
            f"tool {tool_name!r} cannot be scheduled: its schedule vehicle is not registered — "
            f"the tool must carry the backend's {SCHEDULE_EXTENSION!r} extension"
        )
    return branch_name, {
        **tool_kwargs,
        SCHEDULE_NAME_KEY: schedule_name
        or derived_schedule_name(
            tool_name,
            {"tool_name": tool_name, "tool_kwargs": tool_kwargs},
            cadence,
            subject=subject,
            state_binding=state_binding,
            contract=contract,
        ),
        SCHEDULE_CADENCE_KEY: cadence.model_dump(mode="json"),
    }


async def _scheduling_backend_present() -> bool:
    """Whether an installed backend registers the scheduling marker tools."""
    return all(await asyncio.gather(*(tai42_app.tools.has_tool(name) for name in SCHEDULE_MARKER_TOOLS)))


@operation(
    summary="List schedules",
    tags=["schedules"],
    errors=[NotSupportedError, PermissionDeniedError, UnavailableError, OperationFailedError],
    response_model=ScheduleListResponse,
)
async def list_schedules() -> list[dict[str, Any]]:
    """List the installed backend's schedules as ``ScheduleListRow`` dumps; 501 when no scheduling backend is present.

    The backend tool's output is validated as ``list[ScheduleListRow]``; any other shape is a 500 naming
    each violation.
    """
    if not await _scheduling_backend_present():
        raise NotSupportedError(_NO_BACKEND_MESSAGE)
    try:
        raw = await tai42_app.tools.run_tool(SCHEDULE_LIST_TOOL, {})
    except UnknownToolError as exc:
        # Discriminate by NAME — see module docstring for the shared dispatch-wrap contract.
        if exc.tool_name == SCHEDULE_LIST_TOOL:
            logger.warning(
                "list-schedules: %r passed the presence pre-check but did not resolve at dispatch; answering 501",
                SCHEDULE_LIST_TOOL,
            )
            raise NotSupportedError(_NO_BACKEND_MESSAGE) from exc
        logger.exception("list-schedules %r raised unknown-tool %r during execution", SCHEDULE_LIST_TOOL, exc.tool_name)
        raise OperationFailedError(f"schedule listing failed (unknown tool {exc.tool_name})") from exc
    except OperationError:
        raise
    except Exception as exc:
        logger.exception("list-schedules %r raised during execution", SCHEDULE_LIST_TOOL)
        raise OperationFailedError(f"schedule listing failed ({type(exc).__name__})") from exc
    try:
        rows = _SCHEDULE_ROWS.validate_python(raw)
    except ValidationError as exc:
        raise OperationFailedError(
            f"the scheduling backend's {SCHEDULE_LIST_TOOL} returned rows that are not ScheduleListRow: "
            f"{refusals_text(list[ScheduleListRow], exc)}"
        ) from exc
    return [row.model_dump(mode="json") for row in rows]


async def stored_schedules() -> list[ScheduleRecord]:
    """Every stored schedule as :func:`export_schedules_raw` reads it; none where no scheduling backend is installed."""
    try:
        return await export_schedules_raw()
    except NotSupportedError:
        return []


async def export_schedules_raw() -> list[ScheduleRecord]:
    """Dispatch ``backend_export_schedules`` and return its rows validated as ``ScheduleRecord``.

    An in-process helper for the tool-rename SCHEDULE referee — deliberately NOT an
    ``@operation`` HTTP door: exported kwargs can carry sensitive tool arguments (the
    schedules backup section is secret), so the raw records surface only to the
    in-process referee, which reads schedule NAMES from them. Feature-off (no installed
    scheduling backend) raises :class:`NotSupportedError`. An absent ``backend_export_schedules``
    while the marker tools ARE present propagates its ``UnknownToolError`` unchanged, so
    the referee gates the rename loudly rather than treating an unreadable target set as
    "no holders"; every other failure wraps as the discipline in ``list_schedules``, and an export
    that is not ``list[ScheduleRecord]`` is an ``OperationFailedError`` naming each violation.
    """
    if not await _scheduling_backend_present():
        raise NotSupportedError(_NO_BACKEND_MESSAGE)
    try:
        with platform_schedule_export():
            raw = await tai42_app.tools.run_tool(SCHEDULE_EXPORT_TOOL, {})
    except UnknownToolError as exc:
        # The export tool's own absence is NOT feature-off here: the marker tools passed
        # the presence pre-check, so the backend is installed but cannot report its
        # dispatch targets. Propagate loudly — the referee blocks on it.
        if exc.tool_name == SCHEDULE_EXPORT_TOOL:
            raise
        logger.exception(
            "export-schedules %r raised unknown-tool %r during execution", SCHEDULE_EXPORT_TOOL, exc.tool_name
        )
        raise OperationFailedError(f"schedule export failed (unknown tool {exc.tool_name})") from exc
    except OperationError:
        raise
    except Exception as exc:
        logger.exception("export-schedules %r raised during execution", SCHEDULE_EXPORT_TOOL)
        raise OperationFailedError(f"schedule export failed ({type(exc).__name__})") from exc
    try:
        return _SCHEDULE_RECORDS.validate_python(raw)
    except ValidationError as exc:
        raise OperationFailedError(
            f"the scheduling backend's {SCHEDULE_EXPORT_TOOL} returned records that are not ScheduleRecord: "
            f"{refusals_text(list[ScheduleRecord], exc)}"
        ) from exc


async def schedule_names_media(name: str, media_id: str) -> bool:
    """Whether the stored input of the schedule ``name`` names ``media_id``, read whoever acts (the media's reader)."""
    for record in await export_schedules_raw():
        if record.name == name:
            stored = stored_schedule_input(record.kwargs)
            return stored is not None and media_id in stored.attachments
    return False


@operation(
    summary="Get the server date and time",
    tags=["schedules"],
    errors=[],
    response_model=OpaqueJson,
)
async def server_datetime() -> Any:
    """Return the server's current date and time, read from the platform's own clock."""
    return server_time().model_dump()


# The jq-typed flat params carry the ``x-tai42-expression`` vendor annotation so the generated MCP
# tool form recognizes them as jq — the model-level annotation on ``ScheduleCreate`` never reaches
# this FLAT projection, which fastmcp derives from the signature alone. Each door-contract expression
# runs over the schedule's fired tool ARGUMENTS and reads the run's currently parked interactions as
# ``$parked``.
_SCHEDULE_ARGUMENTS_BLURB = "the schedule's fired tool arguments"
_SCHEDULE_PARKED_VARIABLE = (
    "parked",
    "the run's currently parked interactions on the schedule's subject — each with its id, status, "
    "to, asked_by, question and answer-format fields",
    [{"id": "i-42", "status": "asking", "to": "caller", "asked_by": ["main"], "answer_format": "confirm"}],
)


def _schedule_expr_field(label: str, returns: str) -> Any:
    return Field(
        json_schema_extra={
            EXPRESSION_ANNOTATION_KEY: expression_annotation(
                label=label,
                blurb=_SCHEDULE_ARGUMENTS_BLURB,
                variables=[_SCHEDULE_PARKED_VARIABLE],
                returns=returns,
            )
        }
    )


_SCHEDULE_START_EXPR_PARAM = Annotated[
    TemplatedText | None,
    _schedule_expr_field(
        "start expression", "the fired tool's kwargs; absent fires the stored arguments, null starts nothing"
    ),
]
_SCHEDULE_CANCEL_EXPR_PARAM = Annotated[
    TemplatedText | None,
    _schedule_expr_field("cancel expression", "null (cancel nothing), a parked interaction id, or a list of ids"),
]
_SCHEDULE_RESUME_EXPR_PARAM = Annotated[
    TemplatedText | None,
    _schedule_expr_field(
        "resume expression",
        "null (resume nothing), {id, payload} to resume an ask, a bare id to take a waiting outcome, or a list",
    ),
]
_SCHEDULE_EXTRAS_EXPR_PARAM = Annotated[
    TemplatedText | None,
    _schedule_expr_field("extras expression", "the extras mapping handed to the started target; null for no extras"),
]


def _refuse_reserved_schedule_keys(arguments: dict[str, Any]) -> None:
    """Refuse a caller-supplied reserved schedule key in the fired arguments, as a 400.

    The one refusal rule lives in the kit (:func:`assert_no_reserved_schedule_keys`, the same rule
    every backend enqueue door runs); this create door maps its :class:`ReservedScheduleKeyError` to a
    ``BadRequestError`` so the caller sees a 400. It runs BEFORE :func:`_stamp_recurring_reserved`
    stamps the validated door signals, so a forged key never survives to the fire.
    """
    try:
        assert_no_reserved_schedule_keys(arguments)
    except ReservedScheduleKeyError as exc:
        raise BadRequestError(str(exc)) from exc


def _stamp_recurring_reserved(
    arguments: dict[str, Any],
    *,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    runs_as: str | None,
    fingerprint: str | None,
    contract: ParkableDoorMixin,
    has_contract: bool,
) -> None:
    """Stamp the reserved door kwargs a recurring fire's worker ``backend_fire`` pops, from validated fields.

    The binding rides the kit's ``schedule_task`` preparer as the plain ``state_binding`` key; the
    subject, the firing identity ``(runs_as, fingerprint)`` pair and the contract are stamped here as
    reserved args — the raw key never enters the queue in any other form, and the subject never rides
    ``tool_kwargs``.
    """
    if subject is not None:
        arguments[SCHEDULE_SUBJECT_ARG] = subject.model_dump(mode="json")
    if state_binding is not None:
        arguments[SCHEDULE_STATE_BINDING_REQUEST_KEY] = state_binding.model_dump(mode="json")
    if runs_as is not None:
        arguments[SCHEDULE_RUNS_AS_ARG] = runs_as
        arguments[SCHEDULE_RUNS_AS_FINGERPRINT_ARG] = fingerprint
    if has_contract:
        arguments[SCHEDULE_CONTRACT_ARG] = contract.model_dump(mode="json")


async def _fire_run_once(
    dispatch_name: str,
    arguments: dict[str, Any],
    *,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    contract: ParkableDoorMixin,
) -> Any:
    """Fire a run-once (no-cadence) schedule immediately as a first-class door, returning its mapped response.

    Opens the DOOR-form minting frame (``name=None``) so a resume-then-re-park at create carries the
    create fire's ``run_delivery_id``; the create op binds no completion, so ``delivery`` is ``None``
    (a start-only HTTP door). The immediate fire runs under the create caller's own bound identity, and
    ``receives_outcome=True`` returns the dispatch's outcome to the HTTP caller.
    """
    with tool_call_frame(name=None):
        outcome = await fire_schedule_door(
            dispatch_name,
            arguments,
            subject=subject,
            state_binding=state_binding,
            binding_owner=None,
            contract=contract,
            receives_outcome=True,
        )
    return _run_once_response(outcome)


def _run_once_response(outcome: Any) -> Any:
    """Map a run-once fire's ``VisitOutcome`` to the create op's ``OpaqueJson`` response.

    ``result`` → the dispatch's raw body; ``asks`` → the parked caller ask entries;
    ``parked`` → the park notice (the parked interaction ids); ``none`` → ``null``.
    """
    if outcome.kind == "result":
        return outcome.result
    if outcome.kind == "asks":
        return [ask.model_dump(mode="json") for ask in outcome.asks]
    if outcome.kind == "parked":
        return {"parked": outcome.suspended.interaction_ids if outcome.suspended is not None else []}
    return None


@operation(
    summary="Create a schedule",
    tags=["schedules"],
    destructive=True,
    reload_gated=True,
    meta_executor=True,
    errors=[
        BadRequestError,
        ConflictError,
        NotFoundError,
        NotSupportedError,
        PermissionDeniedError,
        UnavailableError,
        OperationFailedError,
        *_OWNER_WRITE_ERRORS,
    ],
    request_model=ScheduleCreate,
    response_model=OpaqueJson,
)
async def create_schedule(
    target_kind: ConversationTargetKind,
    target_name: str,
    tool_kwargs: dict[str, Any],
    input: SessionInput | None = None,  # noqa: A002 - the request member's name
    cadence: ScheduleCadence | None = None,
    schedule_name: str | None = None,
    runs_as: str | None = None,
    subject: StateSubject | None = None,
    state_binding: StateBinding | None = None,
    start_expr: _SCHEDULE_START_EXPR_PARAM = None,
    cancel_expr: _SCHEDULE_CANCEL_EXPR_PARAM = None,
    resume_expr: _SCHEDULE_RESUME_EXPR_PARAM = None,
    extras_expr: _SCHEDULE_EXTRAS_EXPR_PARAM = None,
) -> Any:
    """Schedule a caller-named target to fire on a cadence, or once now with no cadence — a run-ANY-tool door.

    A ``session`` or ``agent`` target's fires are each one input of a session, its stored ``input`` or what its
    ``start_expr`` builds; a run-once one answers ``{session_id, input_id, turn}``. A ``tool`` target's are runs of
    the tool the caller supplies as ``target_name``, so reaching this is arbitrary-tool-execution
    privilege (the recurring firing runs the named tool with real side effects). As a
    "run any tool by name" door it is a tier-1 meta-executor, never projected to the MCP
    surface — matching ``run_tool`` and ``submit_run``.

    The four door-contract jqs make the schedule a parkable-driving door: a recurring fire evaluates
    them each firing over the tool's arguments with ``$parked`` bound; a RUN-ONCE shape (no cadence)
    honours them at the immediate create-time dispatch through the SAME door mechanism. A recurring
    create takes the write rule on ``runs_as`` (required with access control on, refused with it
    off; a key of the acting principal). A run-once schedule carries no ``runs_as`` (the request
    model refuses one), stores nothing and fires now as its caller's bound identity. A recurring
    schedule of a new name is owned by the acting principal and private; one of a name already
    stored is its owner's edit, its ownership kept.
    """
    if not await _scheduling_backend_present():
        raise NotSupportedError(_NO_BACKEND_MESSAGE)
    if target_kind != "tool":
        assert input is not None  # noqa: S101 (ScheduleCreate requires an input on a session or agent target)
        return await create_input_schedule(
            target_kind,
            target_name,
            input,
            cadence=cadence,
            schedule_name=schedule_name,
            runs_as=runs_as,
            subject=subject,
            state_binding=state_binding,
            contract=None if start_expr is None else ParkableDoorMixin(start_expr=start_expr),
        )
    tool_name = target_name
    recurring = cadence is not None
    contract = ParkableDoorMixin(
        start_expr=start_expr, cancel_expr=cancel_expr, resume_expr=resume_expr, extras_expr=extras_expr
    )
    has_contract = any(
        getattr(contract, field) is not None for field in ("start_expr", "cancel_expr", "resume_expr", "extras_expr")
    )
    # The tool and every name its arguments compose must be served, judged over the arguments as given.
    await assert_blob_references_resolve(
        RegistryReference("scheduled tool", tool_name), tool_name, tool_kwargs, "tool_kwargs"
    )
    dispatch_name, arguments = await _resolve_schedule_dispatch(
        tool_name,
        tool_kwargs,
        cadence,
        schedule_name,
        subject=subject,
        state_binding=state_binding,
        contract=contract if has_contract else None,
    )
    _refuse_reserved_schedule_keys(arguments)
    # Admit the binding into the save region before persisting the schedule — a refusal fails the
    # create as a 4xx; a failed dispatch detaches what the create attached; a run-once fire runs
    # after the region, as a use, not a save.
    region = binding_save(instance.app) if state_binding is not None else nullcontext(None)
    async with region as save:
        with definition_door("schedule"):
            await check_schedule_definition(
                save,
                state_binding,
                contract if has_contract else None,
                name=arguments[SCHEDULE_NAME_KEY] if recurring else None,
            )
        fingerprint = await creator_fingerprint(await resolve_caller(), runs_as) if recurring else None
        # Decided here over the exact arguments the dispatch below fires; each recurring fire's tool
        # calls are decided again against the key it runs as.
        await authorize_submitted_tool(dispatch_name, arguments)
        if recurring:
            _stamp_recurring_reserved(
                arguments,
                subject=subject,
                state_binding=state_binding,
                runs_as=runs_as,
                fingerprint=fingerprint,
                contract=contract,
                has_contract=has_contract,
            )

            async def _submit() -> Any:
                # Mark the branch dispatch as the platform's own schedule write: the branch preparer trusts
                # the reserved keys stamped just above only when this marker is on the stack, so a caller who
                # names the ``schedule_task`` branch directly can never forge them. The branch reads, decides
                # and writes the schedule under its lock, its owner's standing held.
                with platform_schedule_write():
                    return await tai42_app.tools.run_tool(dispatch_name, arguments)

            name = arguments[SCHEDULE_NAME_KEY]
            held = await schedule_held_media(name)
            async with record_media_let_go("schedule", name, held, ()):
                return await dispatch_schedule_creation(dispatch_name, _submit)

    async def _fire() -> Any:
        return await _fire_run_once(
            dispatch_name, arguments, subject=subject, state_binding=state_binding, contract=contract
        )

    return await dispatch_schedule_creation(dispatch_name, _fire)


@operation(
    summary="Delete a schedule",
    tags=["schedules"],
    destructive=True,
    reload_gated=True,
    errors=[NotSupportedError, PermissionDeniedError, UnavailableError, OperationFailedError, *_OWNER_ACT_ERRORS],
    response_model=OpaqueJson,
)
async def delete_schedule(schedule_name: str) -> Any:
    """Delete the schedule named ``schedule_name``, its owner's act; 501 when no scheduling backend is present.

    The media its stored input held go with it.
    """
    return await _run_schedule_tool(
        SCHEDULE_DELETE_TOOL, {"name": schedule_name}, door="delete-schedule", act="deletion"
    )


@operation(
    summary="Share a schedule",
    tags=["schedules"],
    reload_gated=True,
    errors=[
        BadRequestError,
        NotSupportedError,
        PermissionDeniedError,
        UnavailableError,
        OperationFailedError,
        *_OWNER_ACT_ERRORS,
    ],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_schedule(schedule_name: str, share_with: ShareWith) -> SharedRecordView:
    """Share the schedule ``schedule_name`` with the principals named, or with ``*``, its owner's act."""
    reply = await _run_schedule_tool(
        SCHEDULE_SHARE_TOOL, {"name": schedule_name, "share_with": share_with}, door="share-schedule", act="share"
    )
    return _shared_view(schedule_name, reply)


@operation(
    summary="Unshare a schedule",
    tags=["schedules"],
    reload_gated=True,
    errors=[NotSupportedError, PermissionDeniedError, UnavailableError, OperationFailedError, *_OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_schedule(schedule_name: str) -> SharedRecordView:
    """Return the schedule ``schedule_name`` to private, its owner's act."""
    reply = await _run_schedule_tool(
        SCHEDULE_UNSHARE_TOOL, {"name": schedule_name}, door="unshare-schedule", act="unshare"
    )
    return _shared_view(schedule_name, reply)


def _shared_view(schedule_name: str, reply: Any) -> SharedRecordView:
    """The schedule's sharing as every share act answers it, from the backend tool's ``shared``/``private`` reply."""
    return SharedRecordView(
        name=schedule_name,
        visibility="shared" if reply["status"] == "shared" else "private",
        shared_with=reply["shared_with"],
    )


async def _run_schedule_tool(tool: str, arguments: dict[str, Any], *, door: str, act: str) -> Any:
    """Dispatch the owner act's schedule ``tool`` with ``arguments``, mapping its failures as every schedule door does.

    ``door`` names the door in the server log, ``act`` the act in a failure's text. 501 when no
    scheduling backend is present; the tool's ``not_found`` reply, the schedule out of the
    caller's reach, is :class:`RecordOutOfReachError`.
    """
    if not await _scheduling_backend_present():
        raise NotSupportedError(_NO_BACKEND_MESSAGE)
    try:
        result = await tai42_app.tools.run_tool(tool, arguments)
    except UnknownToolError as exc:
        if exc.tool_name == tool:
            logger.warning(
                "%s: %r passed the presence pre-check but did not resolve at dispatch; answering 501", door, tool
            )
            raise NotSupportedError(_NO_BACKEND_MESSAGE) from exc
        logger.exception("%s %r raised unknown-tool %r during execution", door, tool, exc.tool_name)
        raise OperationFailedError(f"schedule {act} failed (unknown tool {exc.tool_name})") from exc
    except OperationError:
        raise
    except Exception as exc:
        logger.exception("%s %r raised during execution", door, tool)
        raise OperationFailedError(f"schedule {act} failed ({type(exc).__name__})") from exc
    if isinstance(result, dict) and result.get("status") == "not_found":
        raise RecordOutOfReachError(SCHEDULE_KIND, arguments["name"])
    return result
