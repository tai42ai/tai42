"""Human-messaging facets: webhook verifiers, channels, conversations, and the ask facade."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.channels import Channel, CorrelationStore, InboundAnswerResult, InboundBridge, SendOutcome
from tai42_contract.conversations import (
    AnswerPart,
    ConversationTargetKind,
    DeliveryReceipt,
    InboundRejectionReason,
    TargetBindValidator,
)
from tai42_contract.interactions.answer_check import QuestionFormat
from tai42_contract.interactions.asker import Ask
from tai42_contract.interactions.models import FormReactionEvent, FormShapeError, LocationElement, MediaItem
from tai42_contract.interactions.visit import (
    ParkedEntry,
    RunAnswer,
    SettleVisitClaim,
    ToolHandOver,
    Visit,
    VisitOutcome,
)
from tai42_contract.sessions.record_fire import HandedInput, RecordInputFire
from tai42_contract.states import StateContext
from tai42_contract.webhooks import WebhookVerifier


@runtime_checkable
class AppInteractions(Protocol):
    """The interactions namespace (``app.interactions``) — the ``ask`` facade and answer check."""

    def check_answer(self, question: QuestionFormat, answer: Any) -> Any:
        """Validate ``answer`` against ``question`` — the ONE answer check every door reaches.

        ``question`` is a :class:`~tai42_contract.interactions.QuestionFormat` (the answer
        format plus its payload — no stored request needed). RETURNS the answer the consumer
        receives when it conforms — identical to the input for every format but FORM, whose
        fields hidden by their ``visibleWhen`` conditional (evaluated on the submitted values)
        are removed, so every answer door records the same effective answer. Raises
        :class:`~tai42_contract.interactions.AnswerMismatchError` (carrying the failing field's
        dotted path when the fault locates to one) otherwise. The answer door, the callback
        door, a resumed run's ``visit`` and plugins all validate through this one callable so
        every surface applies identical rules per format.
        """
        ...

    def form_shape_errors(
        self,
        question: QuestionFormat,
        values: Mapping[str, Any],
        *,
        fields: Collection[str] | None = None,
        partial: bool = False,
    ) -> list[FormShapeError]:
        """Every FORM field whose value in ``values`` breaks its declared shape — the ONE shape check.

        ``question`` is a FORM :class:`~tai42_contract.interactions.QuestionFormat`; the check runs
        the same effective schema the answer door applies (per-send option lists, reaction-fed
        choices typed only, fields hidden by their ``visibleWhen`` dropped) plus the platform date
        constraints, and returns at most one :class:`~tai42_contract.interactions.FormShapeError` per
        field (the first broken shape, in schema order) carrying a typed kind, the bound it names
        and the platform's plain sentence. ``fields`` restricts the check to the named top-level
        properties (one step of a stepped form); ``partial=True`` is a mid-form check: nothing is
        demanded (no ``required`` error) and an absent field is not checked. Pure — no store read.
        A surface calls it inside the form before the submit leaves it; the answer door refuses a
        FORM answer with the first error's sentence and field. Raises ``ValueError`` when
        ``question`` is not a FORM carrying an object schema.
        """
        ...

    def question_format(
        self,
        answer_format: str,
        *,
        options: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        pages: list[dict[str, Any]] | None = None,
        reactions: dict[str, Any] | None = None,
    ) -> QuestionFormat:
        """The answer-check view of an ask with these arguments (the parameter names are the ``ask`` tool's own).

        The stored ``format_payload`` minus EXTERNAL's delivery keys (``url``, ``verifier``), ready
        for :meth:`check_answer`. Raises ``ValueError`` for an unknown format, an argument not valid
        for the format, or a value of the wrong shape.
        """
        ...

    async def react(
        self, interaction_id: str, event: FormReactionEvent, partial_values: dict[str, Any]
    ) -> dict[str, Any]:
        """Run an OPEN reacting form's handler for ``event`` with the partial values — the ONE reaction seam.

        A reacting form names a ``reaction_tool`` and declares its triggers in
        ``format_payload["reactions"]``. Every reaction transport (a channel callback, the in-app
        door) routes one event and the values filled so far here: it asserts the interaction is an
        open reacting form, type-validates ``partial_values`` against the stored schema, runs the
        asker's handler through ``run_tool`` under the stored rebound identity with a deadline,
        validates the returned FORM UPDATE (``values``/``errors`` for declared fields, a ``null``
        value clearing its field, ``options`` for option-bearing fields, ``display`` for declared
        slots), and returns it.
        STATELESS: it never records an answer, resolves the interaction, or rewrites the request.
        A handler that raises or misses the deadline surfaces LOUDLY, never a stale/silent value.
        Raises a :class:`~tai42_contract.interactions.FormReactionError` on a closed interaction, a
        malformed request, or a handler failure; its ``reason`` is the door's sentence.
        """
        ...

    async def assert_resume_authorized(self, interaction_id: str) -> None:
        """Authorise the caller to resume (or deliver an outcome for) ``interaction_id`` — or raise.

        A driver's continuation face and cross-driver chain-delivery tool call this with the id
        they are about to resume/deliver-to, BEFORE producing any outcome, because those tools are
        dispatchable by name at the run-tool door and the MCP edge. Authorised only inside the
        platform's own drive (resume, kill or give-up) of that run: it passes iff the ambient
        run-authorization context names ``interaction_id`` directly (the resume origin), OR the
        interaction's stored run delivery identity matches the ambient one (another interaction of
        the same run), OR ``interaction_id`` is a chain key in the driven interaction's recorded
        chain lineage (a cross-driver chain re-entry of a caller the driven run is nested under).
        Raises :class:`~tai42_contract.interactions.ParkResumeUnauthorizedError` for an external
        caller (no origin), an id belonging to another run, or a chain key outside the lineage —
        never a mere presence test. Raises :class:`~tai42_contract.interactions.ParkRunTakenDownError`
        when the ambient drive belongs to a run the platform has taken down.
        """
        ...

    def assert_delivery_authorized(self, completion_id: str | None) -> None:
        """Authorise a door delivery-address tool to fire for ``completion_id`` — or raise.

        A door's out-of-band delivery address is a registered tool the platform's delivery ladder
        fires; the tool calls this at entry with the payload's ``completion_id`` before delivering
        anything. It passes iff the ambient delivery-fire context is set AND equals
        ``completion_id`` — a ``None`` id and a call outside any fire never pass. Raises
        :class:`~tai42_contract.interactions.ParkDeliveryUnauthorizedError` otherwise, so a caller
        naming the address tool directly at the run-tool door or the MCP edge delivers nothing.
        """
        ...

    def redelivery_horizon_seconds(self) -> int:
        """The platform's redelivery retention horizon in seconds.

        The continuation-due record ages out at it and the reaper caps its redelivery backoff at
        it, so no resume redelivery fires past it. A resuming driver derives its own
        resolution-record retention from this value rather than a hard-coded guess.
        """
        ...

    def callback_url_prefix(self) -> str | None:
        """The absolute URL prefix every callback URL this platform mints starts with.

        ``{public base}/api/interactions/callback/``; ``None`` when the deployment configures no
        public base. A component that POSTs an answer to a stored callback URL pins it against this
        prefix first.
        """
        ...

    @property
    def visit(self) -> Visit:
        """The bound, :class:`~tai42_contract.interactions.Visit`-typed shared-visit callable.

        The ONE seam every door drives a parkable run through: it runs the cancel / resume / take /
        start order once for every caller (checks everything before doing anything, cancels,
        resumes or takes at most one action besides cancel, starts the target when nothing was
        resumed, normalises what came back), and returns a
        :class:`~tai42_contract.interactions.VisitOutcome`. A door resolves its own jqs to plain
        values and hands them in; the generic ``list_parked`` / ``resume_parked`` / ``cancel_parked``
        below are thin wrappers over this same seam.
        """
        ...

    async def hand_over_record_input(self, fire: RecordInputFire) -> HandedInput:
        """Hand a record's fire to its ``session`` or ``agent`` target as one input of a session.

        The input is ``fire.built`` where the record's start program built one, else ``fire.default_input``; the fire's
        state binding runs its injections over it, then the one hand-over beside :attr:`visit` writes it, under the
        door context the call runs under. A built input of another shape, or a failed injection, raises before
        anything is written; the input seam's refusals raise as they are.
        """
        ...

    async def hand_over_to_tool(self, fire: ToolHandOver) -> VisitOutcome:
        """Hand a record's fire to its ``tool`` target: the one hand-over drives :attr:`visit` with ``fire`` as given.

        Answers the visit's :class:`~tai42_contract.interactions.VisitOutcome`; the visit's refusals raise as they are.
        """
        ...

    @property
    def settle_visit_claim(self) -> SettleVisitClaim:
        """The bound :class:`~tai42_contract.interactions.SettleVisitClaim` read of a visit's claim.

        Given the :class:`~tai42_contract.interactions.VisitAct` of a resume or take claim whose
        ``committed`` notice a door never saw, it returns the ids no longer open in the interactions
        store. An empty result proves the claim did not commit; a returned id was resolved by some
        door, and the read does not say which.
        """
        ...

    def run_answer(self, outcome: VisitOutcome) -> RunAnswer:
        """The ONE :data:`~tai42_contract.interactions.RunAnswer` a run door hands back for a :class:`VisitOutcome`.

        Discriminated on ``kind``: ``result`` carries the run's own value, ``asks`` the caller ask
        entries the run parked with its re-park sentinel, ``parked`` the sentinel alone, ``none``
        nothing. Both the synchronous run-tool door and the background submit's parked record
        shape a run through this ONE callable, so a poller of either door reads identical bytes.
        It never reveals a wrapped secret — the sync door reveals those on its own ``result`` and
        every recorder masks its own copy. An ``asks``/``parked`` outcome carrying no sentinel
        raises ``RuntimeError``.
        """
        ...

    async def normalise_started(self, value: Any) -> VisitOutcome:
        """Classify a raw start return into a ``started`` :class:`VisitOutcome` over the ambient subject.

        The same normalisation :meth:`visit` applies to what its ``start`` returned — caller asks,
        a re-park, or a final result — exposed for a door that already ran its start INSIDE its own
        :meth:`visit` (a hook fire whose visit owns the run) and only needs the return classified,
        so its record carries the same park answer both direct doors return.
        """
        ...

    async def list_parked(self) -> list[ParkedEntry]:
        """Every parked interaction on the current run's subject — the full parked entries.

        Reads the ambient run's subject candidates and returns the union over its subject keys,
        de-duplicated, each a :class:`~tai42_contract.interactions.ParkedEntry` with its id, status
        (``asking``/``running``/``finished``/``failed``) and the question/answer fields a
        state-backed entry carries. The same rows a door-contract jq reads as ``$parked``.
        """
        ...

    async def list_parked_for(self, context: StateContext | None) -> list[ParkedEntry]:
        """Every parked interaction on ``context``'s subject — the same entries as :meth:`list_parked`.

        A parkable-driving door fetches this over its OWN
        :class:`~tai42_contract.states.StateContext` once and feeds the list to the door-contract
        evaluator as ``$parked``, keeping the contract evaluation a pure function of an injected
        list rather than an ambient read. A ``None`` context has no subject and returns an empty
        list.
        """
        ...

    def current_fire_identity(self) -> tuple[str, str] | None:
        """The bound execution identity as the ``(runs_as, fingerprint)`` pair a worker job carries, or ``None``.

        A backend task enqueued from a run carries this pair onto its worker job, so the job rebinds
        its submitter's identity through the builder; the fingerprint is ``""`` for an account. With
        access control off it is the deployment's own pair. ``None`` when no identity is bound.
        """
        ...

    def bound_execution_identity_for_fire(
        self, runs_as: str | None, fingerprint: str | None, *, owner: str
    ) -> AbstractAsyncContextManager[Any]:
        """An ``async with`` binding a schedule fire's identity, as the ``schedule`` door.

        A scheduled fire has no live caller: the schedule's job carries its ``runs_as`` key and
        per-mint ``fingerprint`` (none for a schedule created with access control off) and the worker
        binds them here; ``owner`` is the schedule's owner as it is at the fire, whose key it must be.
        With access control off the deployment's own identity is bound, whatever the job carries;
        with it on, the identity rebuilt from the key's live grants. Raises, the body never entered,
        when it cannot be bound: the fire does not run.
        """
        ...

    def continuation_job_frame(
        self, runs_as: str | None, fingerprint: str | None, context: StateContext | None
    ) -> AbstractAsyncContextManager[Any]:
        """An ``async with`` running a task's or a callback's worker job as the ``continuation`` door.

        Binds the identity the job carries from its submitter as :meth:`bound_execution_identity_for_fire`
        does, refused for the ``continuation`` door, and deposits ``context`` — the state context the
        job carries — under the ``continuation`` door, its candidates, thread and actor kept; a
        ``None`` context deposits nothing. With access control on, a job carrying no identity fails
        with an internal error, never the door's refusal: its enqueue bypassed the capture.
        """
        ...

    async def resume_parked(self, interaction_id: str, payload: Any = ...) -> VisitOutcome:
        """Resume a parked caller ask with ``payload``, or TAKE its waiting outcome when omitted.

        With ``payload`` given it resumes the ``asking`` caller ask ``interaction_id`` and returns
        the resumed run's normalised outcome; with ``payload`` omitted it TAKES a ``finished``
        entry's waiting outcome (``kind="result"``) or re-raises a ``failed`` one as
        :class:`~tai42_contract.interactions.ParkableRunFailedError`. A live inline receiver, so the
        resumed run's terminal is returned inline rather than delivered out of band.
        """
        ...

    async def cancel_parked(self, ids: list[str]) -> VisitOutcome:
        """Kill the whole run of every parked interaction named in ``ids`` on the current run's subject.

        Each id is torn down through the one teardown seam, which takes the whole run down: every open
        ask of the run, nested runs included and the callers waiting on it; nothing of the run is
        resumed and nothing is said to the person (the channel that delivered an ask releases what it
        held for it, and a door that started the run is delivered ``withdrawn`` once); returns a
        :class:`~tai42_contract.interactions.VisitOutcome` naming the ids cancelled. An id outside
        the run's own parked list raises :class:`~tai42_contract.interactions.ParkedEntryGoneError`
        with nothing cancelled.
        """
        ...

    async def settle_chained_terminal(self, chain_key: str, result: Any) -> Any:
        """Return a chained run's terminal ``result`` with the output stages captured for ``chain_key`` applied.

        A chained run fires its terminal along its routing through this settle: the output stages
        of the preset dispatches its park sat under, captured at the park for the routing keyed
        ``chain_key``, apply in order, innermost first. A stage that refuses the result settles it
        to a :class:`~tai42_contract.interactions.RunFailed` naming the preset. With no stages
        captured for the key the result is returned unchanged.
        """
        ...

    @property
    def ask(self) -> Ask:
        """The bound, :class:`~tai42_contract.interactions.Ask`-typed ``ask`` callable.

        An in-process plugin asks a human without importing the skeleton:
        ``await tai42_app.interactions.ask(question, ..., mode="async",
        expiry_at=...)``. The return shape is the ``Ask`` contract's:
        ``mode="sync"`` returns an :class:`~tai42_contract.interactions.AskAnswer`,
        ``mode="async"`` returns a ``SuspendedInteraction``. Its full call signature is the ``Ask``
        Protocol's, including the per-ask ``on_mismatch`` digression policy and
        the ``wording`` catalogue a channel-delivered ask carries. A facade
        EXPOSURE of the skeleton helper through the already-typed Protocol — no new
        ask semantics.
        """
        ...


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
    """The channel registry namespace (``app.channels``) and inbound-answer ladder."""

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
        calling module's ``__name__``: the owner is the plugin its mount binding names, else the
        module's top-level package.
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
        instead of hand-rolling its own "forward → interpret 2xx/404/400 →
        release/bridge/keep" sequence.

        Returns an :class:`InboundAnswerResult`: the ``outcome`` the channel maps to its
        transport ack, plus the door's ``retry_reason``/``retry_field`` when it rejected
        the answer's content, so a channel that owns its correction surface can render the
        door's specific message.

        A channel computes its own opaque ``correlation_key`` for the participant's address,
        provides the ``answer`` value to forward to the door, its
        :class:`~tai42_contract.channels.CorrelationStore`, and an :class:`InboundBridge` of the
        fields a bridged turn needs.

        SEAM SYMMETRY (``bridge.params`` ↔ answer params): the ``InboundBridge`` may carry opaque
        channel enrichment in ``params`` — the answer-path counterpart of a conversation entry's
        ``params``. The ladder threads it BOTH ways so enrichment is never dropped on either arm:
        the answer is forwarded to the ask's callback door as ``{"answer": answer, "params":
        params}`` (params present only when set), landing on
        :attr:`~tai42_contract.interactions.models.InteractionResponse.params` for the asking run
        to read beside ``answer``; and on the BRIDGE arm the same ``params`` are passed to
        ``accept`` as its entry ``params``. ``bridge.medium_message_id`` rides both arms the same
        way: in the callback body as ``medium_message_id`` (landing on
        :attr:`~tai42_contract.interactions.models.InteractionResponse.medium_message_id`) and to
        ``accept`` on the bridge arm. ``bridge.reply_to_medium_message_id``, the id of the message
        the reply quotes, rides both arms likewise: in the callback body as
        ``reply_to_medium_message_id`` (present only when set, landing on
        :attr:`~tai42_contract.interactions.models.InteractionResponse.reply_to_medium_message_id`)
        and to ``accept`` on the bridge arm. The ladder:

        * No pending ask on the key -> :attr:`InboundAnswerOutcome.NO_CORRELATION`
          with NO side effect: the CALLER bridges the reply as a normal turn (the
          ladder never bridges on a miss, exactly as each channel did by hand).
        * The door accepts (2xx) -> release the correlation, return
          :attr:`InboundAnswerOutcome.FORWARDED`.
        * The door returns 404 (the ask was withdrawn/expired/cancelled) -> release,
          bridge the reply as a fresh turn, return :attr:`InboundAnswerOutcome.BRIDGED`.
        * The door returns 400 on a LIVE ask -> read the door's ``retry_in_place``
          (default True): True keeps the correlation, notifies the participant what's
          expected, fires ONE operator event, returns :attr:`InboundAnswerOutcome.RETRY_KEPT`;
          False (a hard mismatch) releases, notifies the participant the question is closed,
          fires the event, bridges the reply, returns :attr:`InboundAnswerOutcome.BRIDGED`.
        * Anything else (401/413/5xx, or a transport fault) -> do NOT release; raise
          :class:`AnswerForwardError` so the channel's webhook redelivery re-runs the
          ladder. The answer is never silently lost.

        The callback host is pinned to the platform's configured public base before the
        forward; a stored callback whose host does not match is released and treated as
        :attr:`InboundAnswerOutcome.NO_CORRELATION`.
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

    Inbound messages arrive via ``accept``, out-of-band delivery receipts via
    ``record_delivery_status``. Routing-row CRUD, the turn engine and the API
    door are not part of this facet.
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
        payload, a referral, a contact card or a reaction — which a channel adapter encodes as
        string entries a
        route reads deliberately; the platform adds no typed field for those.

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
        inbound (a per-message language hint), captured onto the turn's subject so the
        rendering layer resolves every text template and list format against it — tools and
        state templates never select a language. It seeds a first-contact person's stored
        locale and, absent a stored operator override, is the turn's resolved locale;
        ``None`` means the channel supplied none (no silent default to any language).

        ``form_tag`` is the caller-set opaque per-send correlation the platform handed out with
        the form this submission answers, carried back by the channel and delivered to a tool
        target's payload under the stable ``form_tag`` key BESIDE ``form`` (present only when the
        inbound carried one). It REQUIRES ``form`` — a tag without a submission is refused — and
        the platform bounds it as transport (:func:`~tai42_contract.interactions.models.check_form_tag`)
        but never interprets the value. ``None`` means the channel carried none.
        """
        ...

    async def record_delivery_status(
        self, channel: str, provider_message_id: str, status: DeliveryReceipt, *, errors: Any = None
    ) -> None:
        """Ingest a channel's out-of-band delivery receipt for an outbound message.

        ``provider_message_id`` is one of the ids a prior ``notify`` or ``deliver`` returned,
        resolved to its record through the outbound-id reverse index. ``FAILED`` marks the
        record failed; ``DELIVERED`` confirms a ``provisional`` record. ``errors`` is the
        provider's error detail, carried onto the trace receipt event of a recorded
        ``notify_user`` send. Raises when the id resolves to no record.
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
    ) -> None:
        """Reply once and record a platform event when an inbound content cannot become a turn.

        The ONE shared chokepoint a channel adapter calls instead of silently ack-and-ignoring a
        vendor content it recognises but cannot represent as a turn — an unmappable media kind, a
        file over the platform cap, a byte source it could not fetch, an unsupported content
        type, a body it could not read, or a tap on a choice it can no longer read. Sends a single
        participant notice back over ``channel_id`` to ``recipient`` from ``sender_identity`` (the
        receiving identity, the conversation route's key), and records a platform event naming the generic ``kind``
        refused and the ``reason``, so the drop is operator-visible. The notice is the route's
        ``reply_texts`` member for ``reason`` (``rejected_<reason>``), else the built-in notice.
        ``kind`` is a generic, domain-neutral label (e.g. an
        :class:`~tai42_contract.conversations.InboundMediaKind` value or a channel's neutral
        content word); it names WHAT was refused, never a participant value. ``reason`` selects the
        notice the platform sends. A readable message whose address no conversation route serves
        is a different fault with its own handling — this seam is for content that cannot become
        a turn, whether or not a route serves the receiving identity.
        """
        ...

    async def pending_messages(self, *, after: str) -> list[PendingMessage]:
        """The participant messages accepted after ``after`` on its own thread and not yet carried into a turn.

        ``after`` is a ``message_id``. The ``accepted`` records with ``origin="client"`` and
        ``inbound_kind="message"`` on that message's thread whose acceptance follows it, in
        acceptance order, each a :class:`PendingMessage`. Read-only and in-process (it reads the
        same thread index the turn engine batches over), bounded by the thread's FIFO depth.

        A body running inside a turn asks this — with ``after`` the turn's own lead ``message_id`` —
        to learn whether a newer message is waiting, so it can yield (raise
        :class:`~tai42_contract.conversations.TurnSupersededError`) before an expensive or
        irreversible step. Outside a turn there is no lead message to ask by. An ``after``
        naming no record reads as an empty list; a record already left ``accepted`` is not pending.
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
