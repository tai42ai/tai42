"""Human-messaging facets: webhook verifiers, channels and conversations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.channels import (
    AnswerClaim,
    Channel,
    CorrelationStore,
    InboundAnswerResult,
    InboundBridge,
    MessageReactionIn,
    ReactionClaim,
    SendOutcome,
)
from tai42_contract.conversations import (
    AnswerPart,
    ConversationTargetKind,
    DeliveryReceipt,
    InboundRejectionReason,
    ResolvedReplyTexts,
    TargetBindValidator,
)
from tai42_contract.interactions.models import (
    LocationElement,
    MediaItem,
)
from tai42_contract.webhooks import WebhookVerifier


@runtime_checkable
class AppWebhookVerifiers(Protocol):
    """The webhook-verifier registry namespace (``app.webhook_verifiers``)."""

    def register(self, name: str, verifier: WebhookVerifier) -> None:
        """Register a :class:`WebhookVerifier` under ``name``.

        A provider plugin calls this through the ``tai42_app`` handle when its
        import-only ``webhook_verifier_modules`` entry loads. Registering a name
        already taken raises loudly — a silent overwrite could swap a topic's
        verifier out from under a live binding.
        """
        ...

    def get(self, name: str) -> WebhookVerifier:
        """Fetch a registered verifier by name; raise loudly on an unknown name.

        Resolution happens when a verifier is bound to a public webhook route, so
        an unknown name surfaces at bind time as a loud failure, never a
        silently-unverified door.
        """
        ...


@runtime_checkable
class AppChannels(Protocol):
    """The channel registry namespace (``app.channels``) and the claims of a channel's inbound answers."""

    def register(self, name: str, channel: Channel) -> None:
        """Register a :class:`Channel` under ``name`` and declare its door, ``channel:<name>``.

        A channel plugin calls this through the ``tai42_app`` handle when its
        import-only ``channel_modules`` entry loads. Registering a name already
        taken raises loudly — a silent overwrite could swap the medium a live
        ask is delivered on. Raises ``ValueError`` when the channel declares a
        malformed ``identity_hint`` (see :class:`Channel`).
        """
        ...

    def declare_door(self, name: str, module: str) -> None:
        """Declare channel ``name``'s door, ``channel:<name>``.

        The one declaration of a channel's door. :meth:`register` declares it, and every module of
        a channel plugin that registers a route under it calls this at its import, before its first
        registration, so the door exists whichever module a build imports first. ``module`` is the
        calling module's ``__name__`` (:meth:`register` passes the channel class's module): the owner
        is the plugin whose ``tai-plugin.yml`` is packaged beside ``module``, else the module's
        top-level package.
        """
        ...

    def get(self, name: str) -> Channel:
        """Fetch a registered channel by name; raise loudly on an unknown name.

        Resolution happens when ``ask`` is called with ``channel=name``,
        BEFORE any interaction state is written, so an unknown name surfaces as
        a loud failure, never a question silently delivered nowhere.
        """
        ...

    def names(self) -> list[str]:
        """Every registered channel name, for the channels catalog route."""
        ...

    async def handle_inbound_answer(
        self,
        *,
        channel_id: str,
        correlation_key: str,
        answer: Any,
        store: CorrelationStore,
        bridge: InboundBridge,
    ) -> InboundAnswerResult:
        """Resolve one inbound participant reply against its pending ask.

        This is the ONE shared inbound-answer ladder every correlated channel calls
        instead of hand-rolling its own "claim → read the outcome →
        release/bridge/keep" sequence. The claim is made in this process, never by a request to
        the deployment's own public door.

        Returns an :class:`InboundAnswerResult`: the ``outcome`` the channel maps to its
        transport ack, plus the claim's ``retry_reason``/``retry_field`` when it refused
        the answer's content, so a channel that owns its correction surface can render the
        claim's specific message.

        A channel computes its own opaque ``correlation_key`` for the participant's address,
        provides the ``answer`` value to claim, its
        :class:`~tai42_contract.channels.CorrelationStore`, and an :class:`InboundBridge` of the
        fields a bridged turn needs.

        SEAM SYMMETRY (``bridge.params`` ↔ answer params): the ``InboundBridge`` may carry opaque
        channel enrichment in ``params`` — the answer-path counterpart of a conversation entry's
        ``params``. The ladder threads it BOTH ways so enrichment is never dropped on either arm:
        the answer is claimed with them, landing on
        :attr:`~tai42_contract.interactions.models.InteractionResponse.params` for the asking run
        to read beside ``answer``; and on the BRIDGE arm the same ``params`` are passed to
        ``accept`` as its entry ``params``. ``bridge.medium_message_id`` rides both arms the same
        way: with the claim (landing on
        :attr:`~tai42_contract.interactions.models.InteractionResponse.medium_message_id`) and to
        ``accept`` on the bridge arm. ``bridge.reply_to_medium_message_id``, the id of the message
        the reply quotes, rides both arms likewise: with the claim (landing on
        :attr:`~tai42_contract.interactions.models.InteractionResponse.reply_to_medium_message_id`)
        and to ``accept`` on the bridge arm. The ladder:

        * No pending ask on the key -> :attr:`InboundAnswerOutcome.NO_CORRELATION`
          with NO side effect: the CALLER bridges the reply as a normal turn (the
          ladder never bridges on a miss, exactly as each channel did by hand).
        * The answer is recorded -> release the correlation, return
          :attr:`InboundAnswerOutcome.FORWARDED`.
        * The ask takes no answer any more (answered elsewhere, withdrawn, expired, closed) or
          is a run's to answer -> release, bridge the reply as a fresh turn, return
          :attr:`InboundAnswerOutcome.BRIDGED`.
        * The answer is refused on a LIVE ask -> read the claim's ``retry_in_place``:
          True keeps the correlation, notifies the participant what's
          expected, fires ONE operator event, returns :attr:`InboundAnswerOutcome.RETRY_KEPT`;
          False (a hard mismatch) releases, notifies the participant the question is closed,
          fires the event, bridges the reply, returns :attr:`InboundAnswerOutcome.BRIDGED`.
        * The ask's submit check failed -> do NOT release; raise
          :class:`AnswerForwardError` so the channel's webhook redelivery re-runs the
          ladder. The answer is never silently lost.

        The callback is pinned to the platform's configured public base before the
        claim; a stored callback whose host does not match is released and treated as
        :attr:`InboundAnswerOutcome.NO_CORRELATION`.
        """
        ...

    async def claim_answer(
        self,
        callback_url: str,
        answer: Any,
        *,
        medium_message_id: str | None,
        params: dict[str, str] | None,
        locale: str | None,
    ) -> AnswerClaim:
        """Claim ``answer`` for the question ``callback_url`` names, and say how the claim ended.

        For a channel that keeps its own question records instead of a :class:`CorrelationStore`.
        ``callback_url`` is the delivery's, its last path segment the question's ticket; a ticket
        that resolves to nothing is ``GONE``. The claim is made in this process and does every
        check the public callback door does. ``medium_message_id`` is the id the medium gave the
        reply (``None`` when it gave none) and ``params`` the opaque channel enrichment, bounded by
        :func:`~tai42_contract.entry_params.validate_entry_params`. ``locale`` is the reply's language
        hint, as :meth:`AppConversations.accept` takes it, by which a refusal is told; ``None`` where the
        medium carries none.
        """
        ...

    async def react(self, callback_url: str, event: Any, values: Any, *, locale: str | None) -> ReactionClaim:
        """Run the open form's reaction for ``event`` with the ``values`` filled so far.

        ``callback_url`` is the question's and ``locale`` the language hint of the person's request, as
        :meth:`claim_answer` takes them. Nothing is recorded.
        """
        ...

    def probe_interval_seconds(self) -> int:
        """The seconds between two checks a channel makes of whether its connections still stand.

        One setting of the deployment for every channel; a channel's repeating check reads it at
        each tick.
        """
        ...

    async def record_send_receipt(
        self, channel: str, provider_message_id: str, status: DeliveryReceipt, *, errors: Any = None
    ) -> bool:
        """Post an out-of-band delivery receipt for a ``notify_user`` send back onto its originating trace.

        The send is a ``notify_user`` channel send with no conversation record. The tier-2
        counterpart to the conversation bridge's ``record_delivery_status``: a
        channel's delivery-status webhook calls this when the bridge does not own the
        outbound id (``record_delivery_status`` raised ``LookupError``). It resolves the id
        through the TTL'd send-receipt index and, on a hit, emits a ``delivery_receipt`` event
        into the recorded trace (a FAILED receipt at ERROR level), so the originating trace
        shows delivered-vs-accepted for its sends. ``errors`` carries any provider error
        detail for the event input.

        Returns ``True`` when the id was a known send (event emitted), ``False`` when it
        is not — so the webhook keeps its genuinely-unknown-id log only on a ``False``. A
        no-op returning ``False`` where the send-receipt store is unconfigured.
        """
        ...


class PendingMessage(BaseModel):
    """One participant message accepted on a thread but not yet carried into a turn.

    The projection :meth:`AppConversations.pending_messages` returns, so a body running inside a
    turn can learn a newer message is waiting and stop before an irreversible step. ``message_id``
    is the accepted record's id, ``text`` its verbatim inbound text, ``accepted_at`` the epoch
    seconds it was accepted at (the thread index's own score). Frozen.
    """

    model_config = ConfigDict(frozen=True)

    message_id: str = Field(min_length=1)
    text: str
    accepted_at: float


@runtime_checkable
class AppConversations(Protocol):
    """The conversation bridge's entry surface for medium adapters.

    Inbound messages arrive via ``accept``, a participant's emoji on a message via
    ``accept_reaction``, out-of-band delivery receipts via ``record_delivery_status``.
    Routing-row writes, the turn engine and the API door are not part of this facet.
    """

    async def accept(
        self,
        channel: str,
        our_identity: str,
        client_address: str,
        cap_key: str,
        text: str,
        provider_message_id: str,
        medium_message_id: str | None,
        reply_to_medium_message_id: str | None,
        params: dict[str, str] | None = None,
        form: dict[str, Any] | None = None,
        attachments: list[MediaItem] | None = None,
        location: LocationElement | None = None,
        locale: str | None = None,
        form_tag: str | None = None,
    ) -> str:
        """Accept one inbound channel message, persist it, and return its ``message_id`` (a uuid4).

        Routed to the ``channel:<channel>`` route matching ``(channel, our_identity)``; the
        turn runs as that route's ``runs_as`` key (the deployment, with access control off) and
        answers back over the same channel.
        Idempotent on ``(channel, provider_message_id)`` — a redelivery returns the
        existing ``message_id`` and starts no second turn. Raises when no route matches.
        ``medium_message_id`` is the id the medium gives the message itself, the one a later
        quote names (``None`` only when the medium has no such id); it is not the dedupe key.
        One medium message bridged as several records passes the same ``medium_message_id``
        on each. ``reply_to_medium_message_id`` is the medium's id of the message this one
        quotes (``None`` when it quotes none); required, ``None`` included. A reply's quoted
        message is a typed field: the platform resolves its text from the conversation record
        and hands it to the target as ``reply_to`` (:class:`~tai42_contract.conversations.ReplyTo`).

        ``client_address`` is the conversation identity (its thread and transcript).
        ``cap_key`` is the party the per-address turn cap holds accountable, which the
        door composes: a provider channel passes its attested address (the two match),
        a door that mints its own visitor id passes a key the platform does NOT mint —
        its network client bucket — so the cap bounds spend the visitor cannot reset.
        Required and non-blank; a door that omits it is refused, never defaulted.

        ``params`` are optional entry parameters the door captured with the conversation
        entry, delivered verbatim to a tool target's payload under ``params``;
        ``None``/empty leaves the payload unchanged. The door validates them with
        :func:`~tai42_contract.conversations.validate_entry_params` before accept.
        ``params`` is ALSO the opaque-enrichment seam for the channel-specific inbound
        context that has no shared shape — a tapped reply/list id, a template button
        payload, a referral or a contact card — which a channel adapter encodes as string
        entries a route reads deliberately; the platform adds no typed field for those.

        ``form`` is an optional structured participant submission (an ask-less form's answers)
        riding WITH the required rendered ``text`` — the text stays the whole turn every
        consumer sees, while a tool target's ``start_expr`` may map the structured copy
        from the payload's ``form`` key (present only when the inbound carried one). The
        platform bounds it as pure transport
        (:func:`~tai42_contract.conversations.validate_inbound_form`) and attaches no
        meaning and NO TRUST to the contents: participant-shaped data, never schema-conformant.

        ``attachments`` is the STRUCTURED media the participant sent WITH the message — the
        inbound counterpart of an outbound answer's ``media`` — as :class:`MediaItem`
        (image/document/video/audio; a channel resolves a sticker to image/video, a voice
        note to audio). ``location`` is a :class:`LocationElement` the participant shared. Both
        are machine-consumable content with a shared cross-channel shape, so they are typed
        fields (not ``params``): they land in a tool target's payload under the stable
        ``attachments`` / ``location`` keys, present only when the inbound carried them, so
        a form-/media-unaware target still sees the whole turn as ``text``. ``None`` leaves
        the payload unchanged.

        ``locale`` is the participant's BCP 47 language tag the channel resolved from its native
        inbound, a per-message hint of the conversation's language: the language the
        conversation's run last stated and the person's stored one are tried before it, the
        route's ``locale`` after it. It seeds a first-contact person's stored locale; ``None``
        means the channel supplied none (no silent default to any language).

        ``form_tag`` is the caller-set opaque per-send correlation the platform handed out with
        the form this submission answers, carried back by the channel and delivered to a tool
        target's payload under the stable ``form_tag`` key BESIDE ``form`` (present only when the
        inbound carried one). It REQUIRES ``form`` — a tag without a submission is refused — and
        the platform bounds it as transport (:func:`~tai42_contract.interactions.models.check_form_tag`)
        but never interprets the value. ``None`` means the channel carried none.
        """
        ...

    async def accept_reaction(
        self, channel: str, our_identity: str, client_address: str, cap_key: str, reaction: MessageReactionIn
    ) -> None:
        """Run a participant's emoji on a message, or its removal, as an event of kind ``reaction`` on their thread.

        The route and the thread are found as :meth:`accept` finds them; a target's answer is delivered to the
        participant as any answer is. The event's payload holds ``emoji``, ``removed`` and ``participant`` as
        ``reaction`` gives them, and ``message``, the reacted-to message in the shape of a quoted one
        (:class:`~tai42_contract.conversations.ReplyTo`) under the medium's id. Idempotent on the reaction's
        ``event_id`` within the route: a redelivery starts no second turn.

        ``cap_key`` is the accountable party, as :meth:`accept` takes it. Its reactions are counted apart from its
        messages, each at the route's hourly rate; over it
        :class:`~tai42_contract.conversations.ReactionRateLimitedError` is raised, with nothing recorded, the
        ``event_id`` left free and the participant told nothing. Raises a ``LookupError`` when no route matches or
        the address has no thread on it: a reaction starts no thread.
        """
        ...

    async def record_delivery_status(
        self, channel: str, provider_message_id: str, status: DeliveryReceipt, *, errors: Any = None
    ) -> None:
        """Ingest a channel's out-of-band delivery receipt for an outbound message.

        ``provider_message_id`` is one of the ids a prior ``notify`` or ``deliver`` returned,
        resolved to its record through the outbound-id reverse index. The first report of a message
        stands. ``FAILED`` marks the record failed; ``DELIVERED`` confirms it once every message it
        sent is reported delivered. ``errors`` is the provider's error detail, carried onto the
        trace receipt event of a recorded ``notify_user`` send. Raises when the id resolves to no
        record.
        """
        ...

    async def await_delivery(self, channel: str, provider_message_id: str) -> None:
        """Hold until the medium reports ``provider_message_id`` delivered, or the receipt wait elapses.

        For a channel that declares ``confirms_delivery_by_receipt`` and sends several provider
        messages for one notification: called after each send but the last, so they reach the
        participant in send order. Returns on a DELIVERED receipt; returns after
        ``CONVERSATIONS_DELIVERY_RECEIPT_WAIT_SECONDS`` with one WARNING naming the missing receipt;
        raises ``ChannelDeliveryError(retryable=False)`` carrying the provider's error detail on a
        FAILED receipt. Without a conversations store there is nothing to wait on: returns at once.
        The hold is the platform's own time: it does not spend the send's medium bound
        (``CONVERSATIONS_DELIVERY_SEND_TIMEOUT_SECONDS``) and keeps the claim or record covering the
        send alive; inside an ask's delivery it waits within the question's own deadline.
        """
        ...

    async def send_recorded(
        self,
        *,
        channel: str,
        our_identity: str,
        client_address: str,
        content: AnswerPart,
        send: Callable[[], Awaitable[SendOutcome]],
    ) -> SendOutcome:
        """Record a send a channel plugin makes itself, record first, and return its outcome.

        The platform writes the send's record before ``send`` runs, runs it, then completes
        the record from the returned :class:`SendOutcome` (its identity, address and message
        ids place the record). ``our_identity`` and ``client_address`` are the plugin's
        pre-send address, used only to place a send that never reported an outcome.
        ``content`` is what the send carries, recorded as the record's one part. A send
        that raises leaves a failed record and its error propagates; a send with no
        matching conversation route is sent unrecorded.
        """
        ...

    async def notify_inbound_rejected(
        self,
        *,
        channel_id: str,
        recipient: str,
        sender_identity: str,
        kind: str,
        reason: InboundRejectionReason,
        locale: str | None = None,
    ) -> None:
        """Reply once and record a platform event when an inbound content cannot become a turn.

        The ONE shared chokepoint a channel adapter calls instead of silently ack-and-ignoring a
        vendor content it recognises but cannot represent as a turn — an unmappable media kind, a
        file over the platform cap, a byte source it could not fetch, an unsupported content
        type, a body it could not read, or a tap on a choice it can no longer read. Sends a single
        participant notice back over ``channel_id`` to ``recipient`` from ``sender_identity`` (the
        receiving identity, the conversation route's key), and records a platform event naming the generic ``kind``
        refused and the ``reason``, so the drop is operator-visible. The notice is the reply
        ``rejected_<reason>``, in the route's text for the conversation's language, else the
        built-in one. ``locale`` is the refused inbound's language hint, as :meth:`accept` takes it.
        ``kind`` is a generic, domain-neutral label (e.g. an
        :class:`~tai42_contract.conversations.InboundMediaKind` value or a channel's neutral
        content word); it names WHAT was refused, never a participant value. ``reason`` selects the
        notice the platform sends. A readable message whose address no conversation route serves
        is a different fault with its own handling — this seam is for content that cannot become
        a turn, whether or not a route serves the receiving identity.
        """
        ...

    async def reply_texts(
        self,
        *,
        channel: str,
        our_identity: str | None,
        client_address: str | None,
        inbound_locale: str | None,
    ) -> ResolvedReplyTexts:
        """The replies of the conversation ``client_address`` has with ``our_identity`` on ``channel``.

        They hold the platform's codes and the channel's own, each in the text the route serving
        ``our_identity`` sets for the conversation's language, else the built-in one. The key is the
        conversation, never a question, so a question long gone changes nothing. A channel asks at the moment it
        shows a text and keeps none. ``client_address`` is ``None`` before a person is known: the languages are then
        ``inbound_locale``, the hint of what the person sent (``None`` where the medium carries none), and the
        route's. ``our_identity`` is ``None`` where the medium's own data names none; it, an identity no route
        serves and a deployment with no conversations store give the built-in texts. A store fault raises.
        """
        ...

    async def pending_messages(self, *, after: str) -> list[PendingMessage]:
        """The participant messages accepted after ``after`` on its own thread and not yet carried into a turn.

        ``after`` is a ``message_id``. The ``accepted`` records with ``origin="client"`` and
        ``inbound_kind="message"`` on that message's thread whose acceptance follows it, in
        acceptance order, each a :class:`PendingMessage`. A pairing message (``/link``, ``/unlink``, a
        message carrying a pair code, on a target with multichannel on) is a turn of its own and is never
        listed, so no turn gives way to one. Read-only and in-process (it reads the
        same thread index the turn engine batches over), bounded by the thread's FIFO depth.

        A body running inside a turn asks this — with ``after`` the turn's own lead ``message_id`` —
        to learn whether a newer message is waiting, so it can yield (raise
        :class:`~tai42_contract.conversations.TurnSupersededError`) before an expensive or
        irreversible step. Outside a turn there is no lead message to ask by. An ``after``
        naming no record reads as an empty list; a record already left ``accepted`` is not pending.
        """
        ...

    async def reads_route(self, channel: str, our_identity: str, *, principal: str) -> bool:
        """Whether ``principal`` reads the conversation route bound to ``our_identity`` on ``channel``.

        ``False`` where none is bound to it or it is out of the principal's reach.
        """
        ...

    def register_target_validator(
        self, target_kind: ConversationTargetKind, target_name: str, validator: TargetBindValidator
    ) -> None:
        """Register a bind validator for the ``(target_kind, target_name)`` the plugin OWNS.

        A plugin calls this through the ``tai42_app`` handle when its module loads, naming the
        one tool or agent it owns. A conversation route whose target RESOLVES to that owner (an
        agent is its own name; a tool walks its parent-tool chain, so a preset inherits its base
        tool's owner) consults the validator AFTER the target exists but BEFORE the route is
        written; a validator returning any message lines refuses the creation with them (a 422),
        so a defect the target carries is caught at bind, never deferred to run time. The
        validator is passed the route's full create model and the target's candidate body.
        Registering two validators for one ``(target_kind, target_name)`` raises loudly — a name
        has one owner.
        """
        ...
