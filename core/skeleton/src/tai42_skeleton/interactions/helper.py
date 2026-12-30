"""The author-facing ``ask`` surface — the ``Ask`` contract impl.

Engine-agnostic: it reads no engine context and depends on nothing the engine
threads. Each call generates its own ``interaction_id`` and an optional caller
``group_id`` (uuid4 when absent) and persists the question to Redis. In
``mode="sync"`` it then blocks on a per-interaction reply channel until the answer
returns or the timeout budget elapses (loud ``InteractionTimeoutError`` — never a
silent default); in ``mode="async"`` it PARKS instead — returning a
``SuspendedInteraction`` at once — and a later answer/expiry resumes work out of
band.

The ``external`` answer format acts on an EXTERNAL surface (sign, approve, pay):
the caller blocks exactly as for any other format while the external system
delivers the answer through a public callback route. ``link`` supplies that
surface — a template carrying ``{callback_url}`` or a callable that builds the
external resource from the callback URL and returns its final URL.
"""

from __future__ import annotations

# ``secrets`` is the callback-ticket token source ``ask.timing`` mints with; it is
# re-exported here so this module and the mint reference one shared module object.
import secrets
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel
from tai42_contract.hooks import TopicVerifierBinding
from tai42_contract.interactions import (
    PARK_COMPLETION_WITHDRAWN,
    AnswerMismatchPolicy,
    AskAnswer,
    DeliveryAddress,
    FormData,
    FormPage,
    FormReactions,
    MediaItem,
    SuspendedInteraction,
    Wording,
    check_ask_timing,
)
from tai42_contract.states import THREAD_KIND
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.run_identity import conversation_sender_identity
from tai42_skeleton.interactions.ask import park, validate, wait
from tai42_skeleton.interactions.ask.delivery import DeliveryFrames
from tai42_skeleton.interactions.ask.errors import (
    InteractionCancelledError,
    InteractionLimitError,
    InteractionTimeoutError,
)
from tai42_skeleton.interactions.ask.prepared import AskShape, draft_ask
from tai42_skeleton.interactions.deferred_run import refuse_park_in_deferred_run
from tai42_skeleton.interactions.session_ask import current_session_asker, refuse_elsewhere
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore

if TYPE_CHECKING:
    from redis.asyncio import Redis

__all__ = [
    "DELIVERY_FAILED_EVENT_TOPIC",
    "InteractionCancelledError",
    "InteractionLimitError",
    "InteractionTimeoutError",
    "ask",
    "cancel_parks_for_thread",
    "client_ctx",
    "rekey_park_subjects",
    "secrets",
]

# The platform-event topic emitted when a channel delivery of a question is
# TERMINALLY abandoned (retries exhausted / non-retryable / no budget left). Core
# states the fact; a deployment wires a hook (topic -> a tool such as notify_user, a
# ticket) in config to decide what an operator sees. It RIDES ALONGSIDE the unchanged
# raise that propagates the failure — it never replaces the error path.
DELIVERY_FAILED_EVENT_TOPIC = "interactions_delivery_failed"


@contextmanager
def _question_standing(run_id: str | None, interaction_id: str) -> Iterator[Callable[[], None]]:
    """Pause the asking run's working signal for a persisted question it now waits on.

    The question stands whoever answers it and however it reaches them. The block receives the
    question's close: called, it tells the signal the question was answered. Every failure inside
    the block (a refused delivery, a failed or timed-out wait, a cancel) withdraws it and propagates;
    a normal exit without the close leaves it standing for the ``resumed`` drive that claims a park.
    """
    working_signal.question_sent(run_id, interaction_id)

    def answered() -> None:
        working_signal.question_answered(run_id, interaction_id)

    try:
        yield answered
    except BaseException:
        working_signal.question_withdrawn(run_id, interaction_id)
        raise


async def _addressed_members(
    conn: Redis, store: InteractionStore, members: Sequence[str], addressed: Callable[[DeliveryAddress | None], bool]
) -> list[str]:
    """The ``members`` whose run's delivery address ``addressed`` admits, and those that name nothing live."""
    admitted: list[str] = []
    for member in members:
        target = await store.read_kill_target(conn, member)
        if target is None or addressed(target.delivery):
            admitted.append(member)
    return admitted


async def cancel_parks_for_thread(
    thread_id: str,
    *,
    also_subjects: Sequence[tuple[str, str]] = (),
    addressed: Callable[[DeliveryAddress | None], bool] | None = None,
    reason: str,
) -> list[str]:
    """Kill the whole run of every async ``ask`` park addressed to ``thread_id``, and to each of ``also_subjects``.

    The entry point a conversation thread/route/person delete calls so a parked question the deletion
    would orphan is torn down instead of lingering muted until its expiry deadline. Reaches every park
    through the thread reverse index (a thread-bound background park) UNION the subject index for
    ``(kind=THREAD_KIND, key=thread_id)`` (a conversation park on any scope) UNION the subject index of
    every ``(kind, key)`` in ``also_subjects``, and routes each through the ONE whole-run kill seam
    (:func:`kill_park`): the driver teardown fires, the settle the park owes its channel is completed
    or left to its own record, and the run's single ``withdrawn`` terminal is delivered (nothing is
    said into a thread being erased), never a bare prune. With ``addressed``, only the parks whose run's
    delivery address it admits are killed, and every other stays as it is, still indexed. Runs on one
    connection. A no-op when the interactions store is unconfigured. Idempotent — safe to re-run under a
    delete's retry. Returns the interaction ids reached.
    """
    from tai42_skeleton.interactions.kill import kill_members

    if not interactions_settings().redis.redis_url:
        # Interactions off: no park could ever have been persisted, so there is nothing
        # to cancel (and no Redis to reach for). The delete op proceeds unaffected.
        return []
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as conn:
        thread_members = await store.thread_park_members(conn, thread_id)
        members = [*thread_members, *await store.subject_members(conn, THREAD_KIND, thread_id)]
        for kind, key in also_subjects:
            members.extend(await store.subject_members(conn, kind, key))
        if addressed is not None:
            members = await _addressed_members(conn, store, list(dict.fromkeys(members)), addressed)
            thread_members = [member for member in thread_members if member in members]
        reached = await kill_members(conn, store, members, reason=reason, terminal=PARK_COMPLETION_WITHDRAWN)
        # Reconcile the reverse index: the kill prune already dropped a pruned member, this drops an
        # orphan whose state had vanished, and a concurrently-added park keeps its member.
        await store.reconcile_thread_park_members(conn, thread_id, thread_members)
    return reached


async def rekey_park_subjects(moves: Sequence[tuple[str, str, str]]) -> None:
    """Re-key every park/outcome subject ``(kind, old key)`` onto ``(kind, new key)`` for each move.

    Moves the subject index membership, the stored subject descriptors and the thread index of each
    subject. A move whose two keys are equal is skipped. A no-op when the interactions store is
    unconfigured. Idempotent under retry.
    """
    pending = [(kind, old_key, new_key) for kind, old_key, new_key in moves if old_key != new_key]
    if not pending:
        return
    if not interactions_settings().redis.redis_url:
        return
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as conn:
        for kind, old_key, new_key in pending:
            await store.rekey_subject(conn, kind=kind, old_key=old_key, new_key=new_key)


async def ask(
    question: str,
    *,
    answer_format: str = "text",
    options: list[str] | None = None,
    schema: type[BaseModel] | dict[str, Any] | None = None,
    data: FormData | dict[str, Any] | None = None,
    pages: list[FormPage] | list[dict[str, Any]] | None = None,
    reaction_tool: str | None = None,
    reactions: FormReactions | dict[str, Any] | None = None,
    wording: Wording | dict[str, Any] | None = None,
    time_zone: str | None = None,
    group_id: str | None = None,
    timeout: float | None = None,
    link: str | Callable[[str], Awaitable[str]] | None = None,
    verifier: TopicVerifierBinding | None = None,
    channel: str | None = None,
    recipient: str | None = None,
    on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY,
    sensitive: bool = False,
    audience: str | None = None,
    media: list[MediaItem | dict[str, Any]] | None = None,
    mode: Literal["sync", "async"] = "sync",
    expiry_at: datetime | None = None,
    to: Literal["user", "caller"] = "user",
    payload: dict[str, Any] | None = None,
    on_expiry: Literal["kill", "resume"] = "kill",
) -> AskAnswer | SuspendedInteraction:
    """Ask a human ``question`` and return their answer.

    In ``mode="sync"`` block until the answer returns; in ``mode="async"`` park the caller and
    return a ``SuspendedInteraction`` immediately.

    A sync ask returns an :class:`~tai42_contract.interactions.AskAnswer`: its ``answer`` is
    the typed answer per ``answer_format`` (text->str, confirm->bool, select->chosen value,
    form->validated dict, external->the callback payload), beside it ``reply_to``, the message
    the answering reply quoted (``None`` when it quoted none), and the answer's ``params``.
    Raises ``InteractionTimeoutError`` on expiry, ``InteractionCancelledError`` when the
    question is cancelled, ``InteractionLimitError`` when the ``max_concurrent`` guard trips,
    ``ValueError`` for a bad format/argument combination or a blank ``audience``,
    :class:`~tai42_skeleton.access_control.write_audience.UnknownAudienceError` (a
    ``ValueError``) for an ``audience`` no principal bears,
    :class:`~tai42_skeleton.access_control.write_audience.AudienceOutsidePersonError` when a
    non-administrator addresses a principal outside their own person, and ``RuntimeError``
    when an external question is asked without ``TAI_PUBLIC_BASE_URL``. Invalid ``media`` raises
    ``pydantic.ValidationError``, and one naming a stored media the ask may not take
    ``BadRequestError``, each before any state is written.

    ``link`` is required for ``answer_format="external"`` (unless a ``channel``
    delivers the question) and forbidden otherwise.

    ``verifier`` (a :class:`~tai42_contract.hooks.TopicVerifierBinding`, or its
    ``{"verifier", "config"}`` mapping validated into one before any state is written)
    binds a registered webhook verifier to the external callback so the signed
    server-to-server answer is authenticated before it is recorded; it is only valid
    with ``answer_format="external"`` (a verifier is meaningless without the external
    callback route). It is stashed
    server-side in the ``format_payload`` and stripped from the client frame.

    ``sensitive`` marks the answer body as not-to-be-persisted AND wraps the
    returned ``answer`` in a ``SecretValue``: the caller reaches the real answer only
    through ``reveal()`` (its repr and JSON dump refuse to expose it), while the
    durable answered record keeps only the status (no response body). Use it for
    credentials or personal data.

    ``channel`` names a registered channel that delivers the question to a human
    on an external medium; ``None`` keeps the default Studio-inbox-only surface.
    A set channel forces the ticket + callback-URL mint for EVERY answer format
    (the channel names by it the question a reply answers),
    forbids ``link`` and ``verifier`` (the channel owns delivery, and its
    replies carry no signature). ``answer_format="form"`` is delivered only over a
    channel that advertises ``supports_form_delivery``; a channel without the
    flag refuses the form loudly, naming the channel. A channel form's ``schema``
    must fall in the channel-deliverable subset: root ``{"type": "object"}`` with a non-empty
    ``properties`` map; every property a scalar
    ``string``/``boolean``/``integer``/``number``; ``enum`` only on a ``string``
    property, a non-empty list of strings; a ``required`` list naming only
    declared properties. A schema outside that shared subset raises ``ValueError``
    naming the offending property, before any state is written (a non-channel form
    keeps full schema freedom). On TOP of the shared subset, the named channel's
    OPTIONAL ``validate_form_schema`` hook enforces its own ask-time-knowable
    limits (reserved property names, per-medium caps, question-text caps) over the
    schema AND the question text, also raising ``ValueError`` before any state is
    written — so a question or schema the channel could never render is refused up
    front, never persisted only to fail at delivery. An unknown name raises ``ValueError``
    before any state is written. The timeout budget bounds
    the WHOLE ask — the delivery attempts, their backoff sleeps, AND the answer
    wait together — so delivery time shrinks the answer wait, and a delivery phase
    that consumes the whole budget leaves no wait and times out. A delivery failure
    the channel typed as ``retryable`` is re-attempted (``delivery_max_attempts``,
    exponential backoff, all within that one budget); any other failure, and the
    last retryable one, prunes the question and re-raises (``ChannelDeliveryError``
    for a delivery failure, including a deliver call that does not return within the
    ask's timeout budget) — unless the reply already landed first, in which case the
    recorded answer is returned.

    ``recipient`` is an OPTIONAL per-call address (chat id, phone number, ...)
    carried to the named channel, which validates it against its operator
    allowlist — an unlisted address makes the delivery fail loudly; omitted,
    the channel sends to its operator-configured default recipient. Nothing is
    resolved or validated here beyond presence and non-emptiness (a set value
    must be a non-blank string): the plugin owns the allowlist. ``recipient``
    is forbidden when ``channel`` is ``None`` (an address is meaningless
    without a channel to send on).

    ``on_mismatch`` is the per-ask digression policy the shared inbound-answer
    ladder reads when a LIVE channel-delivered ask REFUSES a participant reply
    (the reply did not fit the format).
    ``AnswerMismatchPolicy.RETRY`` (the default) keeps the ask
    parked and tells the participant what is expected so they answer again in place;
    ``AnswerMismatchPolicy.BRIDGE`` treats an unmatched reply as a DIGRESSION —
    keep the ask parked with NO participant notice and hand the reply to the
    conversation as a fresh routed turn, so the ask ends only by a real answer or
    its timeout. It rides both the durable ``InteractionRequest`` (attribution) and
    the ``ChannelDelivery`` the channel copies onto the ``Correlation`` it parks
    (the ladder's authoritative read). It takes effect only on a channel-delivered
    ask; an inbox-only ask records it but never reaches the ladder.

    ``audience`` is the principal the question is addressed to; the write clamp decides it by
    the asker's role (unset: a non-administrator's ask addresses their own principal, an
    administrator's none) and the record carries its kind beside it. It is the isolation axis — a WHO, distinct from
    ``recipient`` (a channel delivery address — a WHERE) — and the two may be set
    together (address the question to principal A AND deliver it over a channel).

    ``media`` is optional display content rendered WITH the question — a list of
    ``MediaItem`` (or their dict form) each ``{"kind": "image"|"link", "url",
    "caption"?}``. An ``image`` url is an absolute ``https`` URL or a ``data:image/*``
    URI; a ``link`` url is an absolute ``http(s)`` URL; ``caption`` is the image alt
    text / link label. Bounded by a loose item count within a per-question total URI
    budget. It never becomes part of the answer — the human still answers via
    ``answer_format``. It renders in the Studio inbox AND, when a ``channel`` delivers
    the question, rides the delivery (as ``ChannelDelivery.media`` — the SAME stored
    items, each served reference as the channel's reader fetches it) so the
    channel shows it alongside the question text. Media is an ENHANCEMENT, not
    structure, so it rides no capability flag: a channel that renders only text simply
    ignores ``delivery.media`` and shows the question, never refusing the send.
    An item, or a form page's image, naming a stored media by its served reference may be the asking principal's
    pending upload where the question is delivered into a conversation, whose record then
    owns it; any other question takes only a media the platform already holds.

    ``options`` is the SELECT answer set (required there) and, for a ``text`` question,
    an OPTIONAL list of SUGGESTED REPLIES: a tapped option submits its own text as the
    free-text answer (a text answer accepts any string, so a suggested reply constrains
    nothing). It is stored on the question and rides a ``channel`` delivery alike; it is
    forbidden on ``confirm``/``form``/``external``.

    ``data`` and ``pages`` enrich a ``form`` ask for ONE send (forbidden on every other
    format, refused loudly). ``data`` (a ``FormData`` or its dict) prefills ``values``
    into the form's controls and supplies per-send ``options`` — a choice list that
    REPLACES a property's schema ``enum`` for this send only, so a variant needs no
    re-published form. ``pages`` (a list of ``FormPage`` or their dicts) splits the form
    into ordered steps, each naming the top-level properties it collects; every property
    appears exactly once and absent ``pages`` means one page. Both are validated against
    the form's schema when the ``InteractionRequest`` is built (before any state is
    written) and, on a ``channel`` ask, ride the delivery so the channel renders the
    prefill, the per-send choices and the steps; the answer is the union of all fields.

    ``reaction_tool`` and ``reactions`` make a FORM ask REACT while it is open (forbidden on
    every other format). ``reaction_tool`` names a registered tool run — under the park's
    rebound identity and state context — whenever a declared trigger fires; ``reactions``
    (a ``FormReactions`` or its dict) declares those triggers (``field_changed``,
    ``page_advanced``, ``submitted``), the ``choices`` fields a reaction may re-supply and the
    ``deadline_seconds`` one reaction may take (absent, the installation's).
    The two are halves of one declaration: each requires the other, a reacting form must be
    ``mode="async"``, and any ``choices`` field requires the ``submitted`` trigger (the request
    model enforces all three loudly). A reacting form over a ``channel`` requires that channel
    to advertise ``supports_form_reaction`` (refused loudly otherwise); a ``channel=None``
    reacting form is served by the in-app reaction door. Absent both is a static form.

    ``wording`` (a ``Wording`` or its dict) is the OPTIONAL per-send catalogue of the question's
    platform-drawn texts — a form's chrome, a choice list's control words, a non-form question's
    answer controls, the lines of the delivery message, the pages a link opens, the refusal
    sentence the participant reads, and status copy — grouped by what each decorates. Each member
    is admitted only on a send that draws it (a member a format has no control for is refused
    loudly, never silently dropped); absent, every surface shows its own word. It rides a
    ``channel`` delivery so the channel draws the caller's text.

    ``time_zone`` is the IANA time zone of the people asked: a form's moving dates are counted from
    its day (absent, from UTC's), and a date and time answered without an offset is read in it.

    ``mode`` selects the wait discipline. ``"sync"`` (the default) blocks and
    returns the typed answer as described above. ``"async"`` PARKS the caller: it
    persists (and optionally delivers) the question exactly as sync does but
    returns a ``SuspendedInteraction`` sentinel IMMEDIATELY instead of blocking,
    and a later answer OR expiry resumes work out of band by running the CURRENT
    driver's resume continuation. An async ask requires a resuming driver bound in
    the ``resume_continuation_tool`` context AND a bound execution identity to
    rebind that continuation as — both are raised loudly when absent, never
    silently degraded to a blocking wait. One that would park a call deferred past the reply raises
    :class:`~tai42_contract.states.errors.DeferredCallRefusedError`. ``expiry_at`` is the async park deadline
    (when the parked question expires); it is mutually exclusive with a sync
    ``timeout`` (``check_ask_timing`` enforces it) and forbidden with ``mode="sync"``.

    ``to`` addresses the ask. ``"user"`` (the default) is a human answered through the
    inbox/callback/channel surfaces. ``"caller"`` addresses another RUN: the ask carries NO
    out-of-band delivery — no callback ticket, no channel send, no notification — it parks the
    asking run and its answer is handed back by the run that resolves it. A ``"caller"`` ask is
    always ``mode="async"`` (a sync one is refused) and requires an ambient state context.

    ``payload`` is a structured value a ``"caller"`` ask hands the resolving run in place of (or
    beside) ``question``; when given, ``question`` may be empty. Forbidden on a ``"user"`` ask.

    ``on_expiry`` selects what the expiry reaper does when a parked ask's deadline lapses
    unanswered: ``"kill"`` (the default) tears the whole run chain down; ``"resume"`` resumes the
    continuation with the expiry marker. Read only for an async park.

    Inside a session (the session deposited its asker around the act) the ask is the session's:
    addressed to its owner and delivered through its door, so an ``audience`` naming anyone else, a
    ``channel`` and a ``recipient`` raise ``ValueError``; ``mode``, ``to`` and ``on_expiry`` are not
    read, the call waits for the answer the session hands it, and a ``timeout`` is the ask's expiry.
    """
    shape = AskShape(
        question=question,
        options=options,
        data=data,
        pages=pages,
        reaction_tool=reaction_tool,
        reactions=reactions,
        wording=wording,
        time_zone=time_zone,
        link=link,
        group_id=group_id,
        on_mismatch=on_mismatch,
        sensitive=sensitive,
        media=media,
        payload=payload,
    )
    asker = current_session_asker()
    if asker is not None:
        # Inside a session every ask of a person is the session's: addressed to its owner, delivered through its
        # door, and answered to this call whatever ``mode`` or ``to`` it passed; a ``timeout`` is its expiry.
        refuse_elsewhere(asker.owner, audience=audience, channel=channel, recipient=recipient)
        check_ask_timing(timeout=timeout, expiry_at=expiry_at)
        expires = expiry_at if timeout is None else datetime.now(UTC) + timedelta(seconds=timeout)
        return await asker.ask(shape, answer_format=answer_format, schema=schema, verifier=verifier, expiry_at=expires)
    validation = await validate.validate_ask_arguments(
        question,
        answer_format=answer_format,
        options=options,
        schema=schema,
        data=data,
        pages=pages,
        timeout=timeout,
        link=link,
        verifier=verifier,
        channel=channel,
        recipient=recipient,
        audience=audience,
        mode=mode,
        expiry_at=expiry_at,
        to=to,
        payload=payload,
        reaction_tool=reaction_tool,
        reactions=reactions,
        time_zone=time_zone,
    )

    # Async resolves its resume continuation up front, before any state is written: an
    # async ask with no bound driver or no identity to rebind it as is a caller error
    # that must fail loudly. A sync ask carries an empty (all-None) binding.
    park_binding = park.AsyncParkBinding()
    if mode == "async":
        refuse_park_in_deferred_run(to)
        park_binding = park.resolve_async_continuation(to)

    # A ``to="caller"`` ask addresses another RUN, never a human: it performs NO send of any
    # kind (no callback ticket, no external link, no channel delivery). Its
    # question fields are shape-validated above but not acted on; its answer is handed back by
    # the run that resolves it.
    caller_addressed = to == "caller"
    # An ask delivered into the conversation the run answers goes from that conversation's
    # identity on its named route, as the conversation's reply does; any other delivery from the
    # channel's default.
    sender = (
        await conversation_sender_identity(channel, recipient) if channel is not None and not caller_addressed else None
    )

    draft = await draft_ask(
        validation,
        shape,
        park_binding,
        schema=validation.schema,
        verifier=validation.verifier,
        channel=channel,
        recipient=recipient,
        sender_identity=None if sender is None else sender.sender_identity,
        route_name=None if sender is None else sender.route_name,
        mode=mode,
        timeout=timeout,
        expiry_at=expiry_at,
        to=to,
        on_expiry=on_expiry,
        session=None,
    )
    prepared = await draft.persist()
    interaction_id = prepared.interaction_id
    with _question_standing(working_signal.current_run_id(), interaction_id) as answered:
        # Deliver through the channel AFTER the question is persisted (the callback ticket
        # must be claimable before any human can act on it) and BEFORE the blocking wait.
        # A caller-addressed ask is never delivered — it addresses a run, not a human.
        if channel is not None and not caller_addressed:
            await prepared.deliver_frames(DeliveryFrames(first=prepared.delivery_frame(), fallback=None))

        # Async park: the question is persisted (and, when a channel was given, delivered)
        # exactly as sync — but the caller is NOT blocked. Return the sentinel now; a later
        # answer (either door) or the expiry reaper resumes work by running the stored
        # generic continuation as the stored identity.
        if mode == "async":
            # The sentinel names the resume continuation this park was stamped with, so a
            # caller that would adopt the park as its OWN suspended state can check it owns
            # it instead of parking behind a resume fired elsewhere. ``caller_interaction_ids``
            # names this single ask when it is caller-addressed (empty for a user ask), so a
            # driver surfacing a whole step can tell the caller asks apart.
            return SuspendedInteraction(
                interaction_id=interaction_id,
                expiry_at=expiry_at,
                resume_owner=park_binding.continuation_tool,
                interaction_ids=[interaction_id],
                caller_interaction_ids=[interaction_id] if caller_addressed else [],
            )

        answer = await wait.await_answer(
            prepared.store,
            prepared.window,
            interaction_id=interaction_id,
            group=prepared.group,
            reply_key=prepared.reply_key,
            question=question,
            sensitive=sensitive,
        )
        answered()
        return answer
