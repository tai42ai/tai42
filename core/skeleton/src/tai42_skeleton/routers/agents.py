"""HTTP routes for the agents family — ``/api/agents*``, ``/api/agent-defaults``, ``/api/agent-kinds`` (all AUTHED).

The agent-template family is the versioned-document family presets have, as thin adapters over
:mod:`tai42_skeleton.operations.sessions`:

* ``GET /api/agents`` — the one list: the templates in the caller's reach.
* ``POST /api/agents`` — create version 1 (the templates limit, the template's refusals).
* ``POST /api/agents/validate`` — check a draft against the template's refusals.
* ``GET /api/agents/{name}`` / ``DELETE /api/agents/{name}`` — read / delete a template.
* ``GET/POST /api/agents/{name}/versions``, ``GET .../versions/{version}``, ``PUT .../versions/{version}/tags``.
* ``POST /api/agents/{name}/rollback`` / ``.../rename`` / ``.../share`` / ``.../unshare``.
* ``GET /api/agent-defaults`` — the default tools and the default agent file's text.
* ``GET /api/agent-kinds`` — the installed agent kinds.

The one-shot doors stay beside them, bound to the :class:`~tai42_contract.agent.Agent` contract:

* ``GET /api/agents/spec-runnable`` — the authorable agents, ``{name, description, tool_name,
  input_schema, spec_runnable}``; the compose UI's base-agent picker.
* ``POST /api/agents/{name}/runs`` — the agent's input (validated against its ``ToolInput``
  model; 400 on mismatch, 404 on an unknown agent), mapped to ``run`` kwargs through the agent's
  ``from_tool_input`` and driven through ``agent.astream``. The response is an SSE stream: one
  frame per :class:`~tai42_contract.agent.events.StreamEvent`, a terminal ``stream.end`` when the
  iterator completes, or a terminal ``stream.error`` (and a logged traceback) when the agent
  raises. A client disconnect cancels the underlying run so an abandoned request never keeps
  executing.
* ``POST /api/agents/authored/{name}/runs`` — stream a run of an AUTHORED agent (a preset over an
  agent's run tool whose baked fields the agent honors). The baked spec is resolved from the
  ``PresetManager`` in-memory map. The request supplies only the non-baked ``ToolInput`` fields;
  naming a baked field is a loud 400 (never a silent override). The baked spec plus the request
  fields are combined, validated against ``ToolInput``, mapped through ``from_tool_input``, and
  driven through ``astream``. The SSE framing is identical to the plain run door.

The run doors are SSE streams (transport-shaped) that stay handlers; every other door is an
operation adapter. Success bodies are ``{"data": {...}}``; failures are ``{"error": "<message>"}``.
Static paths register before ``{name}``: ``validate`` is POST-only, so a GET or DELETE of a template so named
still reaches ``{name}``; ``spec-runnable`` shadows a template of that name.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

from pydantic import RootModel, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from tai42_contract.agent import Agent
from tai42_contract.agent.events import (
    AsksFinal,
    MessageFinal,
    RecursionLimitFinal,
    StreamEvent,
    StructuredFinal,
    StructuredOutputUnresolvedFinal,
    SuspendedFinal,
)
from tai42_contract.app import tai42_app
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.states import StateSubject
from tai42_contract.tools import tool_call_frame

from tai42_skeleton.agent.thread_reservation import ReservedThreadNamespaceError, run_kwargs_from_tool_input
from tai42_skeleton.app import instance
from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry import DeclaredRouteMetadata
from tai42_skeleton.operations import agents as agent_ops
from tai42_skeleton.operations import operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import read_json_object
from tai42_skeleton.operations.agents import list_spec_runnable_agents as _list_spec_runnable_agents_op
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import create_agent as _create_agent_op
from tai42_skeleton.operations.sessions import delete_agent as _delete_agent_op
from tai42_skeleton.operations.sessions import get_agent as _get_agent_op
from tai42_skeleton.operations.sessions import get_agent_defaults as _get_agent_defaults_op
from tai42_skeleton.operations.sessions import get_agent_version as _get_agent_version_op
from tai42_skeleton.operations.sessions import list_agent_kinds as _list_agent_kinds_op
from tai42_skeleton.operations.sessions import list_agent_versions as _list_agent_versions_op
from tai42_skeleton.operations.sessions import list_agents as _list_agents_op
from tai42_skeleton.operations.sessions import rename_agent as _rename_agent_op
from tai42_skeleton.operations.sessions import rollback_agent as _rollback_agent_op
from tai42_skeleton.operations.sessions import save_agent_version as _save_agent_version_op
from tai42_skeleton.operations.sessions import set_agent_version_tags as _set_agent_version_tags_op
from tai42_skeleton.operations.sessions import share_agent as _share_agent_op
from tai42_skeleton.operations.sessions import unshare_agent as _unshare_agent_op
from tai42_skeleton.operations.sessions import validate_agent as _validate_agent_op
from tai42_skeleton.operations.sessions.doors import API_AGENTS_DOOR
from tai42_skeleton.routers.paths import AGENT_RUNS_TEMPLATE
from tai42_skeleton.tools.turn_budget import drive_live_caller_astream

logger = logging.getLogger(__name__)

# Idle SSE keep-alive cadence — mirrors the interactions stream so a proxy does
# not drop a connection while an agent thinks between events.
_KEEPALIVE_SECONDS = 15
_KEEPALIVE_FRAME = ": keepalive\n\n"
# Flushed immediately at connect, before the first agent event (which can lag while the
# agent thinks). An SSE comment is a no-op to the client parser, but it makes the FIRST
# body byte arrive at connect — so a client whose Fetch resolves the response only on the
# first body byte (Firefox; Chromium resolves on the headers) sees the stream connected in
# ~0.1s instead of waiting up to a keepalive interval for the first frame. Mirrors the
# interactions stream's connect frame.
_CONNECT_FRAME = ": connected\n\n"

# Bound the producer→consumer buffer so a fast agent feeding a stalled client
# applies backpressure (``_produce`` awaits ``queue.put``, which blocks when full)
# instead of accumulating events in memory until the disconnect poll fires.
_MAX_QUEUED_EVENTS = 256

# Terminal frames. ``json.dumps`` (not a hand-written literal) so the payloads
# stay well-formed and any interpolated value is escaped.
_END_FRAME = json.dumps({"type": "stream.end"})

# Same headers the interactions stream route sets: no caching, keep-alive, and
# the nginx no-buffering hint so frames flush as they are produced.
_STREAM_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}


class AgentRunInput(RootModel[dict[str, object]]):
    """The input object for an agent run.

    Fields are agent-specific — validated at runtime against the target agent's
    dynamic ``ToolInput`` model — so the request body is a free-form JSON object
    here.
    """


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def _validation_detail(exc: ValidationError) -> str:
    """Render a validation failure as ``loc: message`` parts without echoing the input values.

    The authored-run input embeds the baked ``fixed_kwargs`` — which can carry
    credentials the runner is not entitled to see — so the surfaced error omits
    the input values that ``str(exc)`` would otherwise include.
    """
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(part) for part in err["loc"])
        parts.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return "; ".join(parts)


def _sse(data: str) -> str:
    """One SSE frame carrying ``data``.

    The event ``type`` is the client's discriminator and rides inside the JSON, so
    no ``event:`` line is emitted.
    """
    return f"data: {data}\n\n"


def _error_frame(exc: BaseException) -> str:
    return _sse(json.dumps({"type": "stream.error", "message": str(exc)}))


# -- the template family and the kinds (operation adapters) ------------------

list_agents = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_agents_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents",
    method="GET",
    action="read",
)

create_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_create_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents",
    method="POST",
    action="write",
)

validate_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_validate_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/validate",
    method="POST",
    action="write",
)

list_spec_runnable_agents = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_spec_runnable_agents_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/spec-runnable",
    method="GET",
    action="read",
)

get_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}",
    method="GET",
    action="read",
)

delete_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}",
    method="DELETE",
    action="write",
)

list_agent_versions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_agent_versions_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/versions",
    method="GET",
    action="read",
)

save_agent_version = register_operation_route(
    tai42_app,
    operation_metadata_of(_save_agent_version_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/versions",
    method="POST",
    action="write",
)

get_agent_version = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_agent_version_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/versions/{version}",
    method="GET",
    action="read",
)

set_agent_version_tags = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_agent_version_tags_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/versions/{version}/tags",
    method="PUT",
    action="write",
)

rollback_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_rollback_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/rollback",
    method="POST",
    action="write",
)

rename_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_rename_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/rename",
    method="POST",
    action="write",
)

share_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/share",
    method="POST",
    action="write",
)

unshare_agent = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_agent_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agents/{name}/unshare",
    method="POST",
    action="write",
)

get_agent_defaults = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_agent_defaults_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agent-defaults",
    method="GET",
    action="read",
)

list_agent_kinds = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_agent_kinds_op),
    door=API_AGENTS_DOOR.name,
    path="/api/agent-kinds",
    method="GET",
    action="read",
)


# -- run route (SSE) ---------------------------------------------------------


async def _build_run_kwargs(
    request: Request, agent: Agent, *, baked: dict[str, Any] | None = None
) -> dict[str, Any] | Response:
    """Read the JSON body, validate it against the agent's ``ToolInput``, and map to run kwargs.

    Rejects a malformed body / an unknown ``ToolInput`` field / a request field
    that names a baked (fixed) one with a loud 400, field-combines the request
    with ``baked``, validates against the agent's ``ToolInput`` and maps through
    ``run_kwargs_from_tool_input``. Returns the run kwargs, or a 400 ``Response``
    on any rejection.

    The validation error is rendered value-free (``_validation_detail``): an authored
    run's ``baked`` fixed kwargs can carry credentials the runner is not entitled to
    see, so the surfaced error names the violated bound, never the input value.
    ``from_tool_input``'s own ``ValueError`` (a conflicting input) is hand-authored, so
    it surfaces verbatim.
    """
    baked = baked or {}
    try:
        body = await read_json_object(request)
    except BadRequestError as exc:
        return _error(exc.message, 400)
    # Reject a body key that is not a ``ToolInput`` field: pydantic's default
    # ``extra="ignore"`` would silently drop a typo'd field and run with its default,
    # so a loud 400 names the offending key(s) instead.
    unknown = sorted(set(body) - set(agent.ToolInput.model_fields))
    if unknown:
        return _error(f"unknown agent input field(s): {', '.join(unknown)}", 400)
    # A baked field is a FIXED, non-overridable constant: a request that names one is
    # rejected loudly — baked never silently wins over a request key, and a request
    # never silently loses to a baked key. (No baked fields ⇒ this never fires.)
    overridden = sorted(set(body) & set(baked))
    if overridden:
        return _error(f"cannot override the fixed field {overridden[0]!r} baked into this authored agent", 400)
    # Field-combine (request + baked) THEN validate THEN map — the same order the tool
    # face applies; the baked fixed kwargs are authoritative.
    try:
        validated = agent.ToolInput(**{**body, **baked})
        run_kwargs = run_kwargs_from_tool_input(agent, validated)
    except ValidationError as exc:
        return _error(f"invalid agent input: {_validation_detail(exc)}", 400)
    except ReservedThreadNamespaceError as exc:
        return _error(str(exc), 400)
    except ValueError as exc:
        return _error(f"invalid agent input: {exc}", 400)
    return run_kwargs


def _subject_from_query(request: Request) -> StateSubject | None:
    """The caller's named subject for an agent-run SSE stream, read off the query.

    ``?subject_kind=&subject_key=&subject_target=`` name the subject an async park of the run
    indexes under (the target scope is the agent, ``target_kind="agent"``). The three must be
    given together or all absent; a partial set is a loud refusal (the subject is malformed).
    ``None`` when the caller named none. The request body stays the free-form agent input.
    """
    params = request.query_params
    kind = params.get("subject_kind")
    key = params.get("subject_key")
    target = params.get("subject_target")
    if kind is None and key is None and target is None:
        return None
    if not (kind and key and target):
        raise ValueError("subject_kind, subject_key and subject_target must be given together")
    return StateSubject(target_kind="agent", target_name=target, kind=kind, key=key)


async def _drive_capturing_terminal(
    agent: Agent,
    run_kwargs: dict[str, Any],
    queue: asyncio.Queue[tuple[str, Any]],
    captured: dict[str, StreamEvent],
) -> Any:
    """Drive the agent run, streaming interim events and capturing the park/final terminal for ``visit``.

    Interim events and an ``InterruptFinal`` (not a park — the client answers it and the drive ends)
    stream live as ``("event", …)``; the park/final terminal (``SuspendedFinal`` /
    ``StructuredFinal`` / ``MessageFinal`` / a typed non-fatal outcome —
    ``StructuredOutputUnresolvedFinal`` / ``RecursionLimitFinal``) is captured WITHOUT streaming and
    its ``visit`` value returned — a :class:`SuspendedInteraction` for a park, the final event itself
    for a finish, so ``visit`` classifies the finish as a ``result`` and re-emits it as the terminal
    frame. ``None`` when the drive ended on an interrupt (already streamed) — ``visit`` classifies it
    ``none``.
    """
    async with drive_live_caller_astream(agent.astream(**run_kwargs)) as events:
        async for event in events:
            if isinstance(
                event,
                SuspendedFinal | StructuredFinal | MessageFinal | StructuredOutputUnresolvedFinal | RecursionLimitFinal,
            ):
                captured["terminal"] = event
                return event.to_suspended_interaction() if isinstance(event, SuspendedFinal) else event
            await queue.put(("event", event))
    return None


def _terminal_stream_item(outcome: Any, captured: StreamEvent | None) -> tuple[str, Any] | None:
    """The ONE terminal SSE item mapped from a ``VisitOutcome`` kind, or ``None`` when none is emitted.

    ``result`` re-emits the captured finish event (the ``StructuredFinal``/``MessageFinal``
    frame); ``parked`` re-emits the captured ``SuspendedFinal`` (the suspended frame carrying the
    park's ``interaction_ids``); ``asks`` emits an :class:`AsksFinal` carrying the caller ask entries;
    ``none`` emits nothing (an interrupt already streamed its ``interrupt_final``).
    """
    if outcome.kind == "result":
        return ("event", outcome.result)
    if outcome.kind == "parked":
        return ("event", captured)
    if outcome.kind == "asks":
        return ("event", AsksFinal(asks=[entry.model_dump(mode="json") for entry in outcome.asks]))
    return None


async def _produce(
    agent: Agent,
    run_kwargs: dict[str, Any],
    queue: asyncio.Queue[tuple[str, Any]],
    *,
    target_name: str,
    subject: StateSubject | None,
) -> None:
    """Drive the agent run through the shared :func:`visit` into ``queue`` as ``(kind, payload)`` items.

    The run drives inside ``visit``'s ``start`` callable: interim events and an interrupt stream live
    as ``("event", …)``, while the park/final terminal is captured and handed to ``visit`` to
    normalise; ``_produce`` then emits EXACTLY ONE terminal frame mapped from the outcome kind before
    ``("end", None)``. A PUSH ``tool_call_frame`` of the target agent's name wraps the whole visit —
    the outermost run start, so it mints the run-delivery id an async park captures — under the
    identity the HTTP guard bound and the subject context under the door it entered through. The live-caller
    budget/attribution seam stays inside the drive. A cancellation (client disconnect) propagates into
    ``astream`` and re-raises so the abandoned run stops.
    """
    from tai42_skeleton.states.api_context import entered_door, live_door_scope

    captured: dict[str, StreamEvent] = {}

    async def start(_extras: Any) -> Any:
        return await _drive_capturing_terminal(agent, run_kwargs, queue, captured)

    try:
        with live_door_scope(entered_door(), subject, attribute=False), tool_call_frame(name=target_name):
            outcome = await tai42_app.interactions.visit(
                target_name=target_name,
                cancel=[],
                resume=[],
                start=start,
                extras={},
                receives_outcome=True,
            )
            terminal = _terminal_stream_item(outcome, captured.get("terminal"))
            if terminal is not None:
                await queue.put(terminal)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Surfaced to the client as a terminal stream.error frame and logged with
        # its traceback where it is drained — never a silent close.
        await queue.put(("error", exc))
    else:
        await queue.put(("end", None))


async def _wait_until_disconnected(request: Request) -> None:
    """Complete once the client has disconnected.

    The run's body has been read in full before the stream starts, so the connection's next
    message is the ``http.disconnect`` the server sends when the client drops (the ASGI
    contract); the read blocks until then. It is a plain await, so cancelling the monitor
    (the stream does once the run has ended) always stops it. Any other message breaks that
    contract and raises.
    """
    message = await request.receive()
    if message["type"] != "http.disconnect":
        raise RuntimeError(
            f"agent run stream: the server delivered {message['type']!r} after the request body was "
            "complete; only 'http.disconnect' may follow it"
        )


def _render_stream_item(kind: str, payload: Any) -> tuple[str, bool]:
    """Map one ``(kind, payload)`` queue item to its SSE frame and whether the stream ends after it.

    An ``event`` dumps the ``StreamEvent`` (never ends), an ``end`` yields the
    terminal end frame, and an error logs the traceback and yields the terminal
    ``stream.error`` frame. Both terminals end the stream.
    """
    if kind == "event":
        return _sse(payload.model_dump_json(fallback=str)), False
    if kind == "end":
        return _sse(_END_FRAME), True
    logger.error("agent run failed while streaming the response", exc_info=payload)
    return _error_frame(payload), True


async def _agent_event_stream(
    request: Request,
    agent: Agent,
    run_kwargs: dict[str, Any],
    *,
    target_name: str,
    subject: StateSubject | None,
) -> AsyncIterator[str]:
    """Yield SSE frames for one agent run.

    One frame per ``StreamEvent`` (via ``model_dump_json(fallback=str)`` so a live
    non-JSON-native payload serializes instead of crashing the stream), a
    keep-alive comment on an idle gap, and a terminal
    ``stream.end``/``stream.error`` frame.

    A disconnect monitor races the event feed; when the client drops, the run's
    producer task is cancelled in ``finally``, which propagates cancellation into
    ``astream`` so the abandoned run stops.
    """
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=_MAX_QUEUED_EVENTS)
    # A persistent get-task across keep-alive timeouts: cancelling and re-issuing
    # a fresh ``queue.get()`` each idle tick could drop an item that arrived at the
    # cancellation boundary, so the same task is kept until it resolves.
    get_task: asyncio.Future[tuple[str, Any]] | None = None
    # Pre-declared so the ``finally`` (which guards on ``is not None``) is valid even if the
    # generator is closed before these tasks are created.
    producer: asyncio.Future[None] | None = None
    monitor: asyncio.Future[None] | None = None
    try:
        producer = asyncio.ensure_future(_produce(agent, run_kwargs, queue, target_name=target_name, subject=subject))
        monitor = asyncio.ensure_future(_wait_until_disconnected(request))
        # Flush a no-op comment at connect, before the first (possibly-slow) agent event, so a
        # fetch-reader client resolves the stream immediately rather than up to a keepalive
        # interval later (see `_CONNECT_FRAME`). This is the FIRST suspension point and MUST
        # sit INSIDE the try: a client disconnect here raises GeneratorExit at the yield, and
        # only an in-try yield lets the finally cancel the producer/monitor — otherwise the
        # live agent run would leak uncancelled.
        yield _CONNECT_FRAME
        while True:
            if get_task is None:
                get_task = asyncio.ensure_future(queue.get())
            done, _pending = await asyncio.wait(
                {get_task, monitor}, timeout=_KEEPALIVE_SECONDS, return_when=asyncio.FIRST_COMPLETED
            )
            if monitor in done:
                # Client gone — stop; ``finally`` cancels the run. A monitor that raised
                # re-raises here.
                monitor.result()
                return
            if get_task not in done:
                yield _KEEPALIVE_FRAME
                continue
            kind, payload = get_task.result()
            get_task = None
            frame, ends = _render_stream_item(kind, payload)
            yield frame
            if ends:
                return
    finally:
        for task in (get_task, monitor, producer):
            if task is not None:
                task.cancel()
        for task in (get_task, monitor, producer):
            if task is not None:
                with suppress(asyncio.CancelledError):
                    await task


@http_surface().custom_route(
    AGENT_RUNS_TEMPLATE,
    door=API_AGENTS_DOOR.name,
    methods=["POST"],
    summary="Stream a run of an agent",
    tags=["agents"],
    request_model=AgentRunInput,
    response_model=None,
    no_body_reason="Agent run: SSE StreamingResponse (text/event-stream)",
    success_media_types={"POST": ("text/event-stream",)},
    declared=DeclaredRouteMetadata(
        reload_gated=True,
        reads_body=True,
        error_statuses=(400, 401, 404),
        success_status=200,
    ),
    action="write",
)
async def run_agent(request: Request) -> Response:
    """Stream a run of the named agent as SSE; 404 for an unknown agent, retriable while a reload holds the gate."""
    name = request.path_params["name"]
    agent = agent_ops._agents_registry().get(name)
    if agent is None:
        return _error(f"no such agent: {name!r}", 404)

    # Read + validate the body and map to run kwargs through the same validated-input ->
    # run-kwargs seam the binding applies (a raw pass-through diverges for any agent
    # whose ``from_tool_input`` renames or derives kwargs).
    run_kwargs = await _build_run_kwargs(request, agent)
    if isinstance(run_kwargs, Response):
        return run_kwargs
    try:
        subject = _subject_from_query(request)
    except ValueError as exc:
        return _error(str(exc), 400)
    return StreamingResponse(
        _agent_event_stream(request, agent, run_kwargs, target_name=name, subject=subject),
        media_type="text/event-stream",
        headers=_STREAM_HEADERS,
    )


# -- authored-agent run route (SSE) ------------------------------------------


@http_surface().custom_route(
    "/api/agents/authored/{name}/runs",
    door=API_AGENTS_DOOR.name,
    methods=["POST"],
    summary="Stream a run of an authored agent",
    tags=["agents"],
    request_model=AgentRunInput,
    response_model=None,
    no_body_reason="Authored-agent run: SSE StreamingResponse",
    success_media_types={"POST": ("text/event-stream",)},
    declared=DeclaredRouteMetadata(
        reload_gated=True,
        reads_body=True,
        error_statuses=(400, 401, 404),
        success_status=200,
    ),
    action="write",
)
async def run_authored_agent(request: Request) -> Response:
    """Stream a run of an authored agent — a preset over an agent's run tool whose baked fields it honors.

    The baked spec is read from the ``PresetManager`` in-memory map (the single
    source of truth for every registered preset — versioning never gates
    streamability). The request body supplies ONLY the remaining,
    non-baked ``ToolInput`` fields; naming a baked field is a loud 400 rather than a
    silent override. The baked fixed kwargs plus the request fields are combined at
    the FIELD level, validated against the agent's ``ToolInput``, and mapped through
    ``from_tool_input`` before ``astream`` — never a raw splat that would bypass
    validation and the field mapping.
    """
    name = request.path_params["name"]
    try:
        spec = instance.app.preset_manager.get_spec(name)
    except PresetNotFoundError:
        return _error(f"no such authored agent: {name!r}", 404)

    # An authored agent is a preset whose base_tool is an agent's run tool (bound
    # under the agent's registration name). A preset over a plain tool is not
    # streamable through this door.
    agent = agent_ops._agents_registry().get(spec.base_tool)
    if agent is None:
        return _error(f"{name!r} is a tool preset, not an authored agent", 400)

    # Read + validate the body against the agent's ``ToolInput``, combining the request
    # fields with the baked fixed kwargs and mapping through ``from_tool_input`` — never
    # a raw splat that would bypass validation and the field mapping.
    run_kwargs = await _build_run_kwargs(request, agent, baked=spec.fixed_kwargs)
    if isinstance(run_kwargs, Response):
        return run_kwargs
    try:
        subject = _subject_from_query(request)
    except ValueError as exc:
        return _error(str(exc), 400)
    return StreamingResponse(
        _agent_event_stream(request, agent, run_kwargs, target_name=spec.base_tool, subject=subject),
        media_type="text/event-stream",
        headers=_STREAM_HEADERS,
    )
