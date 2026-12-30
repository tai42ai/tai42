"""The multichannel pairing / redeem turn and its first-contact greeting and code."""

from __future__ import annotations

import logging
import string
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from tai42_contract.conversations import (
    GREETING_PLACEHOLDER,
    ConversationRoute,
    CrossTargetMergeError,
    NotLinkedError,
    PairCodeInvalidError,
    PairCodeOwnConversationError,
    Person,
    PersonAddress,
)
from tai42_contract.states import PERSON_KIND, THREAD_KIND
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.pairing import Link, Redeem, Unlink, mint_on_route
from tai42_skeleton.conversations.person_thread import written_threads
from tai42_skeleton.conversations.persons import PairingTarget, PersonErasingError
from tai42_skeleton.conversations.thread_ids import person_thread_id, route_thread_id
from tai42_skeleton.conversations.turn.outcome import (
    _FailedOutcome,
    _pairing_reply,
    _ResolvedOutcome,
    _SilentOutcome,
    _SupersededOutcome,
    _text_part,
    _tool_error,
    _ToolOutcome,
    reply_text,
)
from tai42_skeleton.conversations.turn.routing import _Multichannel

logger = logging.getLogger("tai42_skeleton.conversations.turn")

#: A freshly minted pair code and its expiry, as :meth:`ConversationPairCodeStore.mint` returns.
_MintedCode = tuple[str, datetime]

# Fixed, generic pairing-turn replies — no channel names, no links (operators who want
# richer wording compose it from the pairing tool + their own tools).
_LINKED_TEXT = "Done — this conversation is now linked to your other one."
_UNLINKED_TEXT = "Done — this conversation is no longer linked."
_NOT_LINKED_TEXT = "This conversation is not linked to anything, so there is nothing to unlink."
# The UNIFORM redeem refusal: an unknown/expired/already-redeemed code, a cross-target code,
# or a throttled attempt all read the same, so the reply reveals no oracle.
_INVALID_CODE_TEXT = "That pairing code is not valid. It may have expired or already been used."
_OWN_CODE_TEXT = "This code was sent to you here. Send it from your other conversation to link the two."
# A person on either side is being erased: the redeem already consumed the code, so a new one is
# needed, minted in the other conversation.
_LINK_UNAVAILABLE_TEXT = (
    "This conversation can't be linked right now. "
    "Please try again in a moment with a new code: send /link in your other conversation."
)
_UNLINK_UNAVAILABLE_TEXT = "This conversation can't be unlinked right now. Please try again in a moment."


def _template_references_code(template: str) -> bool:
    """Whether a validated greeting template references ``{pairing_code}`` (vs a fixed string).

    A code is minted ONLY when the greeting will actually carry one.
    """
    return any(field == GREETING_PLACEHOLDER for _literal, field, _spec, _conv in string.Formatter().parse(template))


async def _greeting_and_code(
    multichannel: _Multichannel, route: ConversationRoute
) -> tuple[str | None, _MintedCode | None]:
    """The rendered first-contact greeting for a created-now person and the code it minted.

    Returns ``(None, None)`` when the target configures no template. ``{pairing_code}``
    is substituted with a freshly minted code (rotating any open one) that is RETURNED
    so a same-turn ``/link`` can present that SAME live code instead of minting a
    second one; a template with no placeholder mints nothing and returns no code.
    """
    template = multichannel.greeting_template
    if template is None:
        return None, None
    if _template_references_code(template):
        minted = await mint_on_route(route, multichannel.minting_conversation())
        return template.format(pairing_code=minted[0]), minted
    return template.format(), None


def _with_greeting(outcome: _SilentOutcome | _ResolvedOutcome, greeting: str) -> _ResolvedOutcome:
    r"""Prepend ``greeting`` to a DELIVERING outcome as its own LEADING message.

    A greeting is a message of its own, so it becomes the first ordered part ahead of the turn's
    parts; a silent outcome becomes an answered greeting-only reply. A turn whose reply is still to
    come stays ``reply_pending``. The joined answer for a single-part outcome renders as
    ``f"{greeting}\n\n{answer}"``. A failed outcome carries the greeting as a leading part instead
    (:func:`_deliver_with_owed_greeting`), and a superseded outcome delivers nothing and never
    reaches here — its greeting stays owed for the successor.
    """
    parts = [] if isinstance(outcome, _SilentOutcome) else outcome.parts
    return _ResolvedOutcome(parts=[_text_part(greeting), *parts], reply_pending=outcome.reply_pending)


async def _mint_and_owe_greeting(
    multichannel: _Multichannel, thread_id: str, route: ConversationRoute
) -> _MintedCode | None:
    """Mint this first-contact turn's greeting, park it as owed on the thread, and return its pair code.

    Called once, when the turn's person was created (first contact). The rendered greeting is parked
    in the owed-greeting keyspace BEFORE the turn runs, so a supersede or cancel that reaches the
    turn before it delivers leaves the greeting standing for the successor turn to consume. The
    minted ``{pairing_code}`` (if any) is RETURNED so a same-turn ``/link`` presents that SAME live
    code rather than minting a second one; a template with no placeholder mints and returns no code.
    """
    greeting, minted = await _greeting_and_code(multichannel, route)
    if greeting is not None:
        records = cache.get_conversations_manager().records
        await records.record_owed_greeting(thread_id, greeting, carries_pair_code=minted is not None, route=route)
    return minted


async def _deliver_with_owed_greeting(thread_id: str, outcome: _ToolOutcome) -> tuple[_ToolOutcome, str | None]:
    """Prepend the thread's owed first-contact greeting to a DELIVERING ``outcome``.

    Returns ``(outcome, thread_id_to_burn)``: the (possibly greeting-prepended) outcome, and the
    thread whose owed greeting the caller must BURN once this record's guarded persist succeeds
    (``None`` when nothing is owed or the outcome delivers nothing).

    A greeting, once due, is never dropped. A superseded outcome delivers nothing, so the owed
    greeting stays parked and the first successor turn that delivers prepends it. Any other outcome
    delivers a reply (a silent outcome due a greeting becomes an answered greeting-only reply; a
    failed one carries the greeting as a leading part ahead of its failure line), so it READs the
    owed greeting (no delete) and prepends it, naming the thread for the caller to burn AFTER the
    persist — a turn whose persist loses its intake guard never burns, leaving the greeting owed for
    the successor. A turn with none owed reads ``None`` and is left unchanged. Only a message turn
    reaches here, and a failed message turn always delivers a line (:func:`failure_line`).
    """
    if isinstance(outcome, _SupersededOutcome):
        return outcome, None
    greeting = await cache.get_conversations_manager().records.read_owed_greeting(thread_id)
    if greeting is None:
        return outcome, None
    if isinstance(outcome, _FailedOutcome):
        return replace(outcome, leading_parts=(_text_part(greeting),)), thread_id
    return _with_greeting(outcome, greeting), thread_id


@dataclass(frozen=True, slots=True)
class _Standing:
    """What stands on a person's conversation: an operator's hold (a ``manual`` override) and the stated language."""

    held: bool
    locale: str | None


async def _read_standing(thread_ids: Iterable[str]) -> _Standing:
    """What stands on ``thread_ids`` together: a hold where any is held, the language of the first that states one."""
    manager = cache.get_conversations_manager()
    held, locale = False, None
    for thread_id in thread_ids:
        held = await manager.modes.get_mode(thread_id) == "manual" or held
        locale = locale or await manager.records.get_thread_locale(thread_id)
    return _Standing(held, locale)


async def _move_standing(standing: _Standing, *, onto: Iterable[str], ended: Iterable[str]) -> None:
    """Put ``standing`` on each of ``onto``, then clear the mode override and the stated language of each of ``ended``.

    The clearing comes last, so a stop on the way loses nothing that stood.
    """
    manager = cache.get_conversations_manager()
    for thread_id in onto:
        if standing.held:
            await manager.modes.set_mode(thread_id, "manual")
        if standing.locale is not None:
            await manager.records.set_thread_locale(thread_id, standing.locale)
    for thread_id in ended:
        await manager.modes.delete_mode(thread_id)
        await manager.records.delete_thread_locale(thread_id)


async def _run_pairing_turn(
    multichannel: _Multichannel,
    person: Person,
    action: Link | Unlink | Redeem,
    greeting_code: _MintedCode | None,
    route: ConversationRoute,
    locales: tuple[str, ...],
) -> _ToolOutcome:
    """Dispatch a classified pairing action against the multichannel target and return its outcome.

    ``Link`` presents ``greeting_code`` when a first-contact greeting already minted
    one this turn (so only ONE code is minted and the greeting's code stays live), else
    mints its own; ``Redeem`` redeems then ensures BOTH sides and merges; ``Unlink``
    detaches the sending address.

    Error scoping: ONLY the named pairing domain errors (``PairCodeInvalidError``,
    ``CrossTargetMergeError``, ``NotLinkedError``) become the uniform answered refusal — it
    IS the answer, detail logged. A code sent back in the conversation it was minted in
    (``PairCodeOwnConversationError``) is its own answered refusal. A person being erased
    (``PersonErasingError``, from the redeem's ``ensure_provisional`` or ``merge`` or the
    ``/unlink`` ``detach``) is its own answered refusal, ``pairing_link_unavailable`` or
    ``pairing_unlink_unavailable``, logged at WARNING. ANY other exception (a redis fault, a reset) takes
    the platform's standard client-safe ``error`` outcome, so an infra fault never
    masquerades as an invalid code.
    """
    try:
        if isinstance(action, Link):
            code, expires_at = greeting_code or await mint_on_route(route, multichannel.minting_conversation())
            return _pairing_reply(_link_reply(code, expires_at, route, locales))
        if isinstance(action, Unlink):
            await _unlink(multichannel, person)
            return _pairing_reply(reply_text(route, "pairing_unlinked", _UNLINKED_TEXT, locales))
        return await _redeem_turn(multichannel, person, action, route, locales)
    except PersonErasingError as exc:
        logger.warning(
            "conversations: pairing turn on route %r met a person being erased: %s", multichannel.route_name, exc
        )
        if isinstance(action, Unlink):
            return _pairing_reply(reply_text(route, "pairing_unlink_unavailable", _UNLINK_UNAVAILABLE_TEXT, locales))
        return _pairing_reply(reply_text(route, "pairing_link_unavailable", _LINK_UNAVAILABLE_TEXT, locales))
    except NotLinkedError as exc:
        logger.info("conversations: /unlink refused on route %r: %s", multichannel.route_name, exc)
        return _pairing_reply(reply_text(route, "pairing_not_linked", _NOT_LINKED_TEXT, locales))
    except PairCodeOwnConversationError as exc:
        logger.info("conversations: pairing refused on route %r: %s", multichannel.route_name, exc)
        return _pairing_reply(reply_text(route, "pairing_code_own_conversation", _OWN_CODE_TEXT, locales))
    except (PairCodeInvalidError, CrossTargetMergeError) as exc:
        logger.info("conversations: pairing refused on route %r: %s", multichannel.route_name, exc)
        return _pairing_reply(reply_text(route, "pairing_code_invalid", _INVALID_CODE_TEXT, locales))
    except Exception as exc:
        logger.exception("conversations: pairing turn on route %r failed", multichannel.route_name, exc_info=exc)
        return _tool_error(f"pairing turn error: {error_text(exc)}")


async def _unlink(multichannel: _Multichannel, person: Person) -> None:
    """Detach the sending address from ``person`` and give the conversations after it what stood on the joined one.

    Those are the leaving address's threads and, where the person is left with one address, that address's; the
    joined conversation, which nobody writes in then, is cleared.
    """
    persons = cache.get_conversations_manager().persons
    leaving = await persons.detach(
        person.person_id,
        door=multichannel.door,
        our_identity=multichannel.our_identity,
        address=multichannel.address,
    )
    joined = person_thread_id(person.person_id)
    left = await persons.get_by_id(person.person_id)
    staying = written_threads(left) if left is not None else []
    onto = [thread_id for thread_id in (*written_threads(leaving), *staying) if thread_id != joined]
    await _move_standing(await _read_standing([joined]), onto=onto, ended=[] if joined in staying else [joined])


def _taken_over(multichannel: _Multichannel, redeeming: Person, minting: Person) -> list[str]:
    """The threads the two persons write in, each once, the one the code was redeemed in first."""
    here = route_thread_id(multichannel.route_name, multichannel.address)
    of_redeeming = sorted(written_threads(redeeming), key=lambda thread_id: thread_id != here)
    return list(dict.fromkeys([*of_redeeming, *written_threads(minting)]))


async def _redeem_turn(
    multichannel: _Multichannel, person: Person, action: Redeem, route: ConversationRoute, locales: tuple[str, ...]
) -> _ToolOutcome:
    """Redeem a pair code and merge the two persons — behind the brute-force throttle.

    A locked source, and an invalid code, both return the SAME uniform reply (no
    oracle); a valid redeem clears the throttle. The conversation's own code raises
    ``PairCodeOwnConversationError``, which neither counts as an attempt nor clears the
    throttle. The joined conversation takes over what stood on those the two persons wrote in
    (:func:`_read_standing`). The minting side's provisional row is
    ensured from the code's stored value (a tool-minted code may name an address with
    no admitted inbound yet); such a row consumes no greeting — the person is already
    linked, and the greeting predicate fires only at that address's OWN admitted
    inbound, which this is not.
    """
    manager = cache.get_conversations_manager()
    throttle = manager.redeem_throttle
    source = multichannel.throttle_source_key()
    if await throttle.is_locked(multichannel.target, source):
        return _pairing_reply(reply_text(route, "pairing_code_invalid", _INVALID_CODE_TEXT, locales))
    try:
        minting = await manager.pair_codes.redeem(action.code, multichannel.minting_conversation())
    except PairCodeInvalidError:
        await throttle.record_failure(multichannel.target, source)
        return _pairing_reply(reply_text(route, "pairing_code_invalid", _INVALID_CODE_TEXT, locales))
    await throttle.clear(multichannel.target, source)
    minting_person, _created = await manager.persons.ensure_provisional(
        PairingTarget(target_kind=minting.target_kind, target_name=minting.target_name),
        PersonAddress(
            door=minting.door,
            routes=[minting.route_name],
            our_identity=minting.our_identity,
            address=minting.address,
            linked_at=datetime.now(UTC),
        ),
    )
    before = _taken_over(multichannel, person, minting_person)
    standing = await _read_standing(before)
    survivor = await manager.persons.merge(person.person_id, minting_person.person_id)
    joined = person_thread_id(survivor.person_id)
    await _move_standing(standing, onto=[joined], ended=[thread_id for thread_id in before if thread_id != joined])
    # Re-key every park/outcome of the absorbed person onto the survivor, so a resume after the
    # merge addresses the surviving subject (its person id and its aggregated person-thread key).
    from tai42_skeleton.interactions.helper import rekey_park_subjects

    for absorbed_id in {person.person_id, minting_person.person_id} - {survivor.person_id}:
        await rekey_park_subjects(
            [
                (PERSON_KIND, absorbed_id, survivor.person_id),
                (THREAD_KIND, person_thread_id(absorbed_id), person_thread_id(survivor.person_id)),
            ]
        )
    return _pairing_reply(reply_text(route, "pairing_linked", _LINKED_TEXT, locales))


def _link_reply(code: str, expires_at: datetime, route: ConversationRoute, locales: tuple[str, ...]) -> str:
    """The ``/link`` reply carrying the fresh code and its expiry.

    The route's ``reply_texts.pairing_code`` template rendered with the code and the expiry's
    ISO-8601 text when it holds one of ``locales`` (its fields are checked at the route write), else the
    fixed neutral sentence.
    """
    template = route.reply_texts.text("pairing_code", locales) if route.reply_texts is not None else None
    if template is not None:
        return template.format(pairing_code=code, expires_at=expires_at.isoformat())
    return (
        f"Your pairing code is {code}. Send it from your other conversation to link the two. "
        f"It expires at {expires_at.isoformat()}."
    )
