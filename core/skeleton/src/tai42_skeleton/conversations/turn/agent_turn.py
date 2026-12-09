"""Run one agent turn to its resolved outcome, as the route's execution key."""

from __future__ import annotations

import logging
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from tai42_contract.agent.events import (
    InterruptFinal,
    MessageFinal,
    RecursionLimitFinal,
    StructuredFinal,
    StructuredOutputUnresolvedFinal,
    SuspendedFinal,
    final_event_for_value,
)
from tai42_contract.channels import ReplyWindow
from tai42_contract.conversations import ConversationRoute, Person
from tai42_contract.interactions import (
    LocationElement,
    MediaItem,
    RunTerminalFailed,
    binds_caller_ask,
    caller_ask_no_landing_outcome,
    declare_caller_ask_landing,
    reset_park_completion,
    set_park_completion,
)
from tai42_contract.template import TemplatedText
from tai42_contract.tools import tool_call_frame
from tai42_kit.interactions.door_contract import DOOR_START_DEFAULT, evaluate_door_contract, parked_entries_for_jq

from tai42_skeleton.agent.thread_reservation import run_kwargs_from_tool_input
from tai42_skeleton.authz.execution import authorize_execution_agent_run, bind_execution_identity
from tai42_skeleton.conversations.target_validators import caller_ask_landing_for_route
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn.completion_delivery import COMPLETION_TOOL_NAME
from tai42_skeleton.conversations.turn.dispatch import _VisitActs
from tai42_skeleton.conversations.turn.outcome import (
    _ResolvedOutcome,
    _serialize_structured,
    _SilentOutcome,
    _terminal_failure,
    _text_part,
    _tool_error,
    _ToolOutcome,
)
from tai42_skeleton.conversations.turn.tool_turn import _reply_parts, _tool_payload, _tool_reply
from tai42_skeleton.conversations.turn_context import BridgeTurnContext, bridge_turn_context
from tai42_skeleton.interactions.parked_runs import list_parked
from tai42_skeleton.interactions.visit import visit
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.tools.door_run import door_run
from tai42_skeleton.tools.run_value import serialize_tool_result
from tai42_skeleton.tools.turn_budget import drive_live_caller_astream, live_caller_turn

if TYPE_CHECKING:
    from tai42_contract.agent import Agent
    from tai42_contract.interactions import VisitOutcome
    from tai42_contract.states import StateBinding

    from tai42_skeleton.conversations.models import ConversationRecord, TargetAction
    from tai42_skeleton.conversations.turn.overlap import Batch
    from tai42_skeleton.conversations.turn.unseen import ThreadUnseen

logger = logging.getLogger("tai42_skeleton.conversations.turn")


class AgentStartError(ValueError):
    """An agent start input the route refuses or the agent's ``ToolInput`` rejects: the author's error."""


def _agent_start_input(text: str, start: Any) -> dict[str, Any] | None:
    """The agent's run-tool input for this turn, or ``None`` when no start runs.

    :data:`DOOR_START_DEFAULT` (no ``start_expr``) → ``{"user_message": ...}`` from the rendered turn
    text, in the template's JSON wire shape; ``None`` (``start_expr`` yielded null) → no start; a dict
    (the ``start_expr`` object) → that dict. It is plain JSON: the door's state binding runs its
    expressions over it and writes its injections into it.
    """
    if start is DOOR_START_DEFAULT:
        return {"user_message": TemplatedText(content=text).model_dump(mode="json")}
    return start


def _agent_run_kwargs(agent: Agent, run_input: dict[str, Any]) -> dict[str, Any]:
    """Map the run input to the agent's ``astream`` kwargs, as every door maps an agent's run-tool input.

    The route owns the run's identity — its thread and the keys the agent reports steer the run's own
    continuity (``Agent.addressed_memory(...).keys``) — so an input naming one is refused, whichever
    author slot (``start_expr`` or a binding injection) set it; the input then validates against the
    agent's ``ToolInput`` and maps through the one reservation seam every door uses. Any refusal raises
    :class:`AgentStartError`.
    """
    agent_cls = type(agent)
    owned = sorted(({"thread_id"} & set(run_input)) | agent_cls.addressed_memory(run_input).keys)
    if owned:
        raise AgentStartError(f"an agent target's start input must not set the route-owned key(s) {owned}")
    try:
        return run_kwargs_from_tool_input(agent, agent_cls.ToolInput.model_validate(run_input))
    except ValueError as exc:
        raise AgentStartError(str(exc)) from exc


def _binding_output(terminal: Any) -> Any:
    """The drive's terminal as the value a run of the agent's tool returns on every other door.

    A door binding's updates evaluate over it, so an update's ``.`` is the same whichever door ran
    the agent — live here, or deferred to a parked run's terminal, which run_tool reduced: the
    run's value (a message final → its text; a structured final → its data; a typed non-fatal
    outcome as it is; no terminal → ``""``) goes through the same tool-result reduction
    :func:`serialize_tool_result`. A park passes through (not a success, so no update applies).
    """
    if isinstance(terminal, MessageFinal):
        value: Any = terminal.text
    elif isinstance(terminal, StructuredFinal):
        value = terminal.data
    elif isinstance(terminal, StructuredOutputUnresolvedFinal | RecursionLimitFinal):
        value = terminal
    elif terminal is None:
        value = ""
    else:
        return terminal
    return serialize_tool_result(value)


def _has_pending_caller_ask(parked: list[dict[str, Any]]) -> bool:
    """Whether a caller ask is still ``asking`` (or its resume still ``running``) on the run's subject.

    A fresh agent start while one stands would run a second turn against a thread whose caller is
    still owed an answer, so the start is refused.
    """
    return any(entry.get("to") == "caller" and entry.get("status") in ("asking", "running") for entry in parked)


async def _drive_agent_terminal(agent: Agent, run_kwargs: dict[str, Any]) -> Any:
    """Drive the agent run to its terminal and return the value ``visit`` normalises.

    A park (:class:`SuspendedFinal`) → a :class:`SuspendedInteraction`; a finish
    (:class:`StructuredFinal` / :class:`MessageFinal`) → the final event itself (``visit`` classifies
    it a ``result``). An :class:`InterruptFinal` is not answerable by a background turn, so it is
    raised. Routed through the shared live-caller seam so the turn is budgeted and its trace
    attributed.
    """
    async with drive_live_caller_astream(agent.astream(**run_kwargs)) as events:
        async for event in events:
            if isinstance(event, SuspendedFinal):
                return event.to_suspended_interaction()
            if isinstance(event, InterruptFinal):
                raise RuntimeError(f"agent raised an interrupt ({event.interrupt_id}) a background turn cannot answer")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
            if isinstance(
                event, StructuredFinal | MessageFinal | StructuredOutputUnresolvedFinal | RecursionLimitFinal
            ):
                return event
    return None


def _final_event(result: Any) -> StructuredFinal | MessageFinal:
    """A finished agent run's terminal as a final event, whichever path produced it.

    The start drive yields the final event itself; a resume returns the run's plain terminal value,
    which the platform's value rule maps to the SAME final event (a ``str`` → a message final, any
    other value → a structured final). A typed non-fatal outcome (structured-output re-prompt cap
    reached, or the recursion limit hit) — arriving as the event from the start drive or as the same
    model from a resumed ``run`` — surfaces as a :class:`StructuredFinal` carrying the outcome's own
    fields as data, so ``reply_expr`` can branch on the typed outcome rather than a generic failure.
    Both paths reach :func:`_agent_result_outcome` as one shape.
    """
    if isinstance(result, StructuredOutputUnresolvedFinal | RecursionLimitFinal):
        return StructuredFinal(data=result.model_dump(mode="json"))
    if isinstance(result, StructuredFinal | MessageFinal):
        return result
    return final_event_for_value(result)


async def _agent_result_outcome(
    route: ConversationRoute,
    final: StructuredFinal | MessageFinal,
    *,
    turn: dict[str, object],
    parked: list[dict[str, Any]],
) -> _ToolOutcome:
    """Map a finished agent run's terminal to an outcome.

    With no ``reply_expr`` the structured final is serialized to one string (a message final passes
    its text); an empty answer is the SAME client-safe error the fresh-turn path gives. With a
    ``reply_expr`` set the structured data (a message final's text) is the ``.`` mapped through it,
    skipping the string serialization, and a null/blank reply is a designed silent outcome.
    """
    structured = final.data if isinstance(final, StructuredFinal) else final.text
    if route.reply_expr is None:
        text = _serialize_structured(structured) if isinstance(final, StructuredFinal) else final.text
        if not text.strip():
            return _tool_error("agent produced an empty answer")
        return _ResolvedOutcome(parts=[_text_part(text)])
    reply = await _tool_reply(route, structured, turn=turn, asks=[], parked=parked)
    parts = _reply_parts(reply)
    if parts is None:
        return _SilentOutcome()
    return _ResolvedOutcome(parts=parts)


async def _agent_asks_outcome(
    route: ConversationRoute, asks: list[dict[str, Any]], *, turn: dict[str, object], parked: list[dict[str, Any]]
) -> _ToolOutcome:
    """Map a run that asked its caller through ``reply_expr`` (``.`` null, ``$asks`` the entries), or silent."""
    reply = await _tool_reply(route, None, turn=turn, asks=asks, parked=parked)
    parts = _reply_parts(reply)
    if parts is None:
        return _SilentOutcome()
    return _ResolvedOutcome(parts=parts)


async def _agent_outcome_of_visit(
    route: ConversationRoute, outcome: VisitOutcome, *, turn: dict[str, object], parked: list[dict[str, Any]]
) -> _ToolOutcome:
    """Map an agent run's :class:`VisitOutcome` to the turn's outcome.

    ``result`` → the finished run mapped through ``reply_expr`` (or serialized); ``asks`` → the caller
    asks mapped through ``reply_expr`` or silent; ``parked`` (a user ask) → silent, its answer
    delivered out of band; ``none`` (the drive ended with no terminal event, a malformed empty run) →
    the SAME client-safe error the fresh-turn path gives for an empty answer, never a silent drop.
    """
    if outcome.kind == "result":
        return await _agent_result_outcome(route, _final_event(outcome.result), turn=turn, parked=parked)
    if outcome.kind == "asks":
        asks = parked_entries_for_jq(outcome.asks)
        return await _agent_asks_outcome(route, asks, turn=turn, parked=parked)
    if outcome.kind == "parked":
        return _SilentOutcome()
    return _tool_error("agent produced an empty answer")


async def _run_agent_turn(
    route: ConversationRoute,
    text: str,
    thread_id: str,
    client_address: str,
    *,
    record: ConversationRecord,
    batch: Batch,
    person: Person | None = None,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
    reply_window: ReplyWindow,
    unseen: ThreadUnseen,
    state_binding: StateBinding | None,
) -> tuple[_ToolOutcome, TargetAction]:
    """Run one agent turn as the route's execution key, through the shared visit; return its outcome and target action.

    The identity is bound for the turn's duration and the run authorized against it before the agent
    runs. The route's door contract (``cancel_expr`` / ``resume_expr`` / ``start_expr`` /
    ``extras_expr``) is evaluated over the turn payload with the run's parked interactions bound as
    ``$parked``; ``start_expr`` builds the agent's run-tool input (default ``{user_message}``), the
    cancel/resume jqs act on the parked interactions, and the terminal maps to a reply. A start runs
    inside the route's ``state_binding`` (``None`` for none), applied around the drive: its injections
    write the run input before it maps to the agent's kwargs, the binding is deposited so a park
    inside the run carries it to the resume, and its updates apply over the run's value after a clean
    terminal. A denied run, an invalid start input, a mid-turn error (a failed injection or update
    included), an interrupt or an empty answer becomes a client-safe ``error`` outcome; a run that
    parks a USER ask is a silent outcome, its resumed answer delivered out of band through the bound
    completion continuation; a run that asks its CALLER maps through ``reply_expr``.

    The turn-scoped bridge context is established around the agent invocation so an in-process builtin
    the agent calls (``set_conversation_mode``) reads the current conversation's thread from it. The
    completion continuation (:data:`COMPLETION_TOOL_NAME`) is bound for the run's duration, carrying
    this turn's ``thread_id``, its intake ``message_id`` (the late-path deliverer rebuilds
    ``$turn`` from that stored record) and its ``inbound_kind`` (who sent the turn, which decides
    whether a failure owes the participant a line): it is the deferred-response delivery path that lets an async
    ask park here (a run with none bound refuses the ask loudly pre-persist), and a resumed run's
    final answer fires it to post the reply back into this thread. The outermost minting call frame is
    a PUSH of the target agent's name (the agent drive is not a tool dispatch, so nothing else pushes
    it), so the run's first ask records ``asked_by == [agent]``; it mints the run-delivery id and
    reads the bound completion as this run's out-of-band delivery address.
    """
    acts = _VisitActs()
    agent = accessors._agent_registry().get(route.target_name)
    if agent is None:
        return _tool_error(f"agent {route.target_name!r} is not registered"), acts.action
    payload = _tool_payload(
        route,
        text,
        client_address,
        thread_id,
        record=record,
        batch=batch,
        person=person,
        params=params,
        form=form,
        form_tag=form_tag,
        attachments=attachments,
        location=location,
        reply_window=reply_window,
        unseen=unseen,
    )
    parked = parked_entries_for_jq(await list_parked())
    try:
        contract = await evaluate_door_contract(route, payload, parked)
    except Exception as exc:
        logger.exception(
            "conversations: evaluating the door contract for route %r failed with %s",
            route.route_name,
            type(exc).__name__,
        )
        return _tool_error(f"door contract error ({type(exc).__name__})"), acts.action
    run_input = _agent_start_input(text, contract.start)
    # A start runs only when the visit does not resume/take first (the pending-caller-ask guard
    # below refuses the actual start). The visit cancels before it starts, so a caller ask this
    # turn's ``cancel_expr`` names leaves nobody owed an answer and does not hold the start back.
    cancelled = set(contract.cancel)
    still_parked = [entry for entry in parked if entry.get("id") not in cancelled]
    if run_input is not None and not contract.resume and _has_pending_caller_ask(still_parked):
        logger.warning(
            "conversations: agent route %r cannot start a turn while a caller ask is pending", route.route_name
        )
        return _tool_error(
            "a caller question is still pending on this thread; the run cannot start until it is answered"
        ), acts.action
    # The caller-ask landing this door declares (it can land IFF the route carries both reply and
    # resume paths). Declared around the drive so the ask park seam fails any caller ask the agent
    # resolves INSIDE itself, at any depth; the fail-fast below uses the same fact where the tool set
    # is exact, so no run is driven when the refusal is already certain.
    landing = caller_ask_landing_for_route(route)
    turn_context = BridgeTurnContext(
        thread_id=thread_id,
        route_name=route.route_name,
        channel=route.channel,
        our_identity=route.our_identity,
        client_address=client_address,
    )

    async def _start(start_input: dict[str, Any], _extras: Any) -> Any:
        # The agent frame (opened below) carries the door's extras, so the drive reads them off the
        # ambient frame; the visit-validated ``extras`` argument is unused here. The door run applies
        # the route's state binding around the drive, under the turn's budget: its injections write
        # the run input before it maps to the agent's kwargs, and its updates apply over the run's
        # value after a clean terminal.
        async with (
            live_caller_turn(),
            door_run(accessors._app(), state_binding, start_input, route.target_name) as run,
        ):
            run_kwargs = _agent_run_kwargs(agent, start_input)
            # FAIL FAST where the run's tool set is EXACT: the per-call set the input carries, else
            # the agent's statically-declared one. A run that WILL bind the caller-ask tool on a door
            # with no landing is failed as the typed run failure before the drive — the SAME failure
            # the seam raises, so a door that cannot host a caller ask never drives one.
            if binds_caller_ask(run_kwargs.get("tool_names", agent.tool_names)) and not landing.can_land:
                raise RunTerminalFailed(caller_ask_no_landing_outcome(landing.label))
            terminal = await _drive_agent_terminal(agent, {**run_kwargs, "thread_id": thread_id})
            run.observe(_binding_output(terminal))
            return terminal

    try:
        with bridge_turn_context(turn_context):
            async with bind_execution_identity(
                route.execution_key, bound_fingerprint=route.execution_key_fingerprint
            ) as identity:
                await authorize_execution_agent_run(identity, route.target_name)
                completion_token = set_park_completion(
                    COMPLETION_TOOL_NAME,
                    {
                        "message_id": record.message_id,
                        "inbound_kind": record.inbound_kind,
                        "target_name": route.target_name,
                    },
                    thread_id=thread_id,
                )
                try:
                    # The outermost minting call frame as a PUSH of the agent's name, under the
                    # bound identity and completion, carrying the door's extras: it mints the
                    # run-delivery id and reads the completion as the run's out-of-band address, and
                    # wraps the whole visit (a start OR a resume). ``visit`` gets no state binding: the
                    # start applies the route's binding around its own drive. The declared landing wraps
                    # the drive so a caller ask the agent resolves inside itself is judged by this door's
                    # fact.
                    with (
                        tool_call_frame(name=route.target_name, extras=contract.extras),
                        declare_caller_ask_landing(landing),
                    ):
                        outcome = await visit(
                            target_name=route.target_name,
                            cancel=contract.cancel,
                            resume=contract.resume,
                            start=None if run_input is None else partial(_start, run_input),
                            extras=contract.extras,
                            receives_outcome=True,
                            on_act=acts.notice,
                        )
                finally:
                    reset_park_completion(completion_token)
    except RunTerminalFailed as exc:
        # A run's failed terminal RAISES this typed run failure — the agent's own, or a caller ask
        # with no landing (the fail-fast above, or the seam inside the run), never a tool-level error
        # the model could route around. Surface it through the door's failure path: record the
        # opaque payload WHOLE and carry the target's reply when the failure has one; the line the
        # participant reads is resolved at the record seam (``failure_line``). Caught BEFORE the
        # generic arm so the payload is preserved.
        failed = _terminal_failure(exc)
        logger.exception("conversations: agent turn for route %r failed: %s", route.route_name, failed.error)
        return failed, acts.action
    except PermissionDeniedError as exc:
        return _tool_error(f"turn denied: {exc}"), acts.action
    except AgentStartError as exc:
        logger.warning("conversations: agent route %r built an invalid start input: %s", route.route_name, exc)
        return _tool_error(f"start error: {exc}"), acts.action
    except Exception as exc:
        # A failed turn becomes a logged error OUTCOME, not a swallowed error.
        logger.exception("conversations: turn for route %r failed", route.route_name, exc_info=exc)
        return _tool_error(f"turn error: {exc}"), acts.action
    resolved = await _agent_outcome_of_visit(
        route, outcome, turn=cast("dict[str, object]", payload["turn"]), parked=parked
    )
    return resolved, acts.action
