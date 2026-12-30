"""The hand-over: what a record's fire gives its target, beside the one seam a parkable run is driven through.

A tool target goes through :func:`~tai42_skeleton.interactions.visit.visit` as it is given. A session or agent target
is one input of a session, written through the input seam under the fire's door and key, with the shaped input and the
state binding the fire built where it built them: its turn is handed that input and applies that binding's updates at
its end. A ``session`` target names its session; an ``agent`` target's is the one the map gives the record's key,
opened on its first fire, or one opened for a fire that takes no entry; one that ended between its look-up and the
write is looked up once more. The target is a name its record holds: one nothing stands under is refused in those
words before a session is looked up, opened or written to. An input the session would refuse is refused before one is
opened for it. One fire is one input: a fire handed over again under the input id it was first handed over under
answers the input it delivered.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, overload

from tai42_contract.interactions import ToolHandOver, VisitOutcome
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, SESSION_KIND, HandedInput, SessionInput
from tai42_kit.ownership import held_name_gone

from tai42_skeleton.app import instance
from tai42_skeleton.interactions.record_media_claims import claim_record_media, drop_record_claims
from tai42_skeleton.interactions.visit import visit
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim, serving_session
from tai42_skeleton.operations.sessions.session_open import (
    fire_session_opened,
    opened_template,
    record_key_session_opened,
)
from tai42_skeleton.operations.sessions.session_views import caller
from tai42_skeleton.sessions.input_admission import refuse_empty_input
from tai42_skeleton.sessions.input_binding import InputBinding
from tai42_skeleton.sessions.input_media import refuse_unread_attachments
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.inputs import INPUT_MEDIA_KIND, find_input


@dataclass(frozen=True, slots=True)
class SessionTarget:
    """A ``session`` target: the session every fire's input goes to."""

    session_id: str


@dataclass(frozen=True, slots=True)
class AgentTarget:
    """An ``agent`` target: the template a session is opened from, and the record's key the map holds it under.

    ``claim`` ``None`` opens a session for the fire alone, mapped to no key.
    """

    agent: str
    claim: RecordKeyClaim | None


@dataclass(frozen=True, slots=True)
class SessionHandOver:
    """A fire at a session or an agent target: its input's id, the input it writes, its reply address.

    ``shaped`` and ``binding`` are the input its turn is handed and the binding it runs under, where the fire built
    them; ``body`` is then the shaped input's text and attachments.
    """

    target: SessionTarget | AgentTarget
    input_id: str
    body: SessionInput
    shaped: ShapedInput | None = None
    binding: InputBinding | None = None
    reply_to: dict[str, Any] | None = None


async def _assert_target_stands(target: SessionTarget | AgentTarget) -> None:
    """Raise :class:`HeldNameGoneError` for a target no record stands under."""
    kind, name = (
        (SESSION_KIND, target.session_id) if isinstance(target, SessionTarget) else (AGENT_TEMPLATE_KIND, target.agent)
    )
    if not await instance.app.ownership.registration(kind.key).records_named((name,)):
        raise HeldNameGoneError(held_name_gone(kind.noun.one, name))


async def _refuse_undeliverable(target: AgentTarget, request: SessionHandOver) -> None:
    """Refuse the input a session opened now for ``target`` would refuse, as its door does.

    Each attachment is claimed for the input as the door claims it and the claim dropped: the door's own write
    claims it again. The attachments of an input a serving session takes are its door's alone to check.
    """
    refuse_empty_input(request.body)
    attachments = request.body.attachments
    if not attachments:
        return
    principal = caller()
    if (
        target.claim is not None
        and await serving_session(target.claim, owner=principal, agent=target.agent) is not None
    ):
        return
    template = await opened_template(target.agent, None)
    await refuse_unread_attachments(template.kind, attachments)
    claims = await claim_record_media(INPUT_MEDIA_KIND, request.input_id, attachments, principal=principal)
    await drop_record_claims(INPUT_MEDIA_KIND, request.input_id, claims)


async def _session_of(request: SessionHandOver) -> str:
    target = request.target
    if isinstance(target, SessionTarget):
        return target.session_id
    await _refuse_undeliverable(target, request)
    if target.claim is None:
        return await fire_session_opened(target.agent)
    return await record_key_session_opened(target.agent, target.claim)


async def _delivered_to(session_id: str, request: SessionHandOver) -> HandedInput:
    answer = await deliver_input(
        session_id,
        request.body,
        reply_to=request.reply_to,
        input_id=request.input_id,
        shaped=request.shaped,
        binding=request.binding,
    )
    return HandedInput(session_id=session_id, input_id=answer["input_id"], turn=answer["turn"])


async def _handed_to_session(request: SessionHandOver) -> HandedInput:
    held = await find_input(request.input_id)
    if held is not None:
        return HandedInput(session_id=held.session_id, input_id=held.input_id, turn=held.turn)
    await _assert_target_stands(request.target)
    session_id = await _session_of(request)
    try:
        return await _delivered_to(session_id, request)
    except ConflictError:
        if not isinstance(request.target, AgentTarget):
            raise
    return await _delivered_to(await _session_of(request), request)


@overload
async def hand_over(request: ToolHandOver) -> VisitOutcome: ...


@overload
async def hand_over(request: SessionHandOver) -> HandedInput: ...


async def hand_over(request: ToolHandOver | SessionHandOver) -> VisitOutcome | HandedInput:
    """Give a record's fire to its target: the visit's outcome for a tool, the input a session holds for the others.

    Runs under the fire's door context and bind, which the session input's door and key are read from. A session or an
    agent no record stands under raises :class:`~tai42_contract.ownership.HeldNameGoneError`.
    """
    if isinstance(request, SessionHandOver):
        return await _handed_to_session(request)
    return await visit(
        target_name=request.target_name,
        cancel=request.cancel,
        resume=request.resume,
        start=request.start,
        extras=request.extras,
        state_binding=request.state_binding,
        binding_owner=request.binding_owner,
        receives_outcome=request.receives_outcome,
        on_act=request.on_act,
    )


__all__ = [
    "AgentTarget",
    "SessionHandOver",
    "SessionTarget",
    "hand_over",
]
