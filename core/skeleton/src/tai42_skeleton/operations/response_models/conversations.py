"""Response models for the conversations operations: routes, threads, transcripts, modes and target configs."""

from __future__ import annotations

from typing import Annotated, ClassVar

from pydantic import BaseModel, Discriminator, Field, RootModel, Tag
from tai42_contract.conversations import (
    ROUTE_KIND,
    ApiConversationRouteCreate,
    ChannelConversationRouteCreate,
    ConversationDoor,
    ConversationMode,
    ConversationTargetKind,
    PersonAddress,
    ReplyTextDeclaration,
    TargetConversationConfig,
    route_door_tag,
)
from tai42_contract.interactions import NON_BLANK_PATTERN
from tai42_contract.ownership import OwnedKind, OwnedRecord

from tai42_skeleton.conversations.mode import ModeSource
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.record_pages import TranscriptOrder
from tai42_skeleton.conversations.send_models import AskReplyView, AskSendView


class RouteConnectionView(BaseModel):
    """The connection a route names, beside the identity of its account.

    ``refusal`` is why the route's owner cannot use it now, ``null`` where they can; it is absent on a
    route the caller does not own.
    """

    connection_id: str
    account_identity: str
    refusal: str | None = None


class ApiConversationRouteView(ApiConversationRouteCreate, OwnedRecord):
    """A stored ``api`` conversation route as every read serves it.

    The client-supplied fields plus the ownership fields and the server-derived
    ``runs_as_fingerprint``, with ``callback_secret`` OMITTED — reads always strip it, so the view
    never advertises a field the wire withholds. The one-time ``callback_secret`` is returned
    separately by the create door. ``connection`` is always ``null``.
    """

    ownership_kind: ClassVar[OwnedKind] = ROUTE_KIND

    connection: RouteConnectionView | None = None


class ChannelConversationRouteView(ChannelConversationRouteCreate, OwnedRecord):
    """A stored ``channel`` conversation route as every read serves it: plus its ownership fields.

    ``our_identity`` is always present; ``connection`` is the one it names, ``null`` where it names none.
    """

    ownership_kind: ClassVar[OwnedKind] = ROUTE_KIND

    our_identity: Annotated[str, Field(pattern=NON_BLANK_PATTERN)]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues] - the contract's frozen model is never written, so the view narrows it
    connection: RouteConnectionView | None = None


#: A stored conversation route as every read serves it, discriminated on its door's kind.
ConversationRouteView = Annotated[
    Annotated[ApiConversationRouteView, Tag("api")] | Annotated[ChannelConversationRouteView, Tag("channel")],
    Discriminator(route_door_tag),
]


class ConversationRouteViewBody(RootModel[ConversationRouteView]):
    """One stored conversation route as a read serves it (the door's view variant)."""


class ConversationRouteListEnvelope(BaseModel):
    """A page of conversation routes (each secret-stripped) with the total count.

    ``unreadable`` counts the indexed routes whose row was gone or unparseable, so a shorter
    page is a truthful count and never a silent cut.
    """

    items: list[ConversationRouteView]
    total: int
    unreadable: int = 0


class ConversationRouteCreateResult(BaseModel):
    """The created/replaced route.

    ``callback_secret`` is the api-door callback signing secret surfaced ONCE (``null`` for a channel
    route); ``route`` is the stored view with its secret stripped.
    """

    created: bool
    route_name: str
    route: ConversationRouteView
    callback_secret: str | None


class ConversationReplyCodes(BaseModel):
    """The replies a route's door admits in ``reply_texts``: the platform's, and those its channel declares."""

    platform: list[ReplyTextDeclaration]
    channel: list[ReplyTextDeclaration]


class ConversationRecordView(ConversationRecord):
    """A conversation answer record as a read door serves it.

    The route's owner reads every field; a send record's ``attempts`` is ``null``, since the only
    count taken of one is its ask's, in ``ask``. Every other reader reads the caller_view subset,
    which withholds the route-key's internal detail — ``door``, ``our_identity``,
    ``provider_message_id``, ``callback_url``,
    ``error``, ``attempts``, the per-part ``sends`` and all of ``ask`` but ``sensitive`` and of
    ``ask_reply`` but ``answer`` are present only for the route's owner.
    """

    door: ConversationDoor | None = None  # pyright: ignore[reportIncompatibleVariableOverride] - the view is a schema, never written as a record: a reader but the owner has no door
    attempts: int | None = None  # pyright: ignore[reportIncompatibleVariableOverride] - the view is a schema, never written as a record: a send counts its attempts in ``ask``
    ask: AskSendView | None = None  # pyright: ignore[reportIncompatibleVariableOverride] - the view is a schema, never written as a record: the ask is served as its own view
    ask_reply: AskReplyView | None = None  # pyright: ignore[reportIncompatibleVariableOverride] - the view is a schema, never written as a record: the reply is served as its own view


class ThreadSummaryRow(BaseModel):
    """One thread's activity summary, drawn from its newest readable record.

    ``last_activity_at`` is the route index's own sort score; ``last_delivery_status`` is
    that record's delivery-status wire string.
    """

    thread_id: str
    client_address: str
    last_activity_at: float
    message_count: int
    last_delivery_status: DeliveryStatus


class ThreadSummaryEnvelope(BaseModel):
    """A page of thread summaries.

    ``next_cursor`` is ``null`` on the last page; ``examined`` counts the threads this page looked at;
    ``truncated`` is ``true`` when a filtered scan spent its budget before the page filled, so more matches
    may lie past ``next_cursor``; ``unreadable`` counts the threads with no readable record, omitted
    from the page.
    """

    items: list[ThreadSummaryRow]
    total: int
    page_size: int
    next_cursor: str | None
    examined: int
    truncated: bool
    unreadable: int = 0


class TranscriptEnvelope(BaseModel):
    """A page of a thread's records (whole records for the route's owner, else the caller_view subset).

    ``order`` is the direction served; ``next_cursor`` is ``null`` on the last page; ``examined`` counts the
    records this page looked at; ``truncated`` is ``true`` when a filtered read — a search, or a linked
    program's read of a person thread — spent its budget before the page filled, so more matches may lie
    past ``next_cursor``; ``total`` counts the matches this page found on a filtered read, the thread's
    indexed records otherwise; ``unreadable`` counts the members whose row was gone or unparseable, omitted
    from the page. ``person_id`` names the linked person a person thread belongs to now and
    ``person_addresses`` their addresses on the routes the caller reads, each with those of its routes,
    empty for a reader of none (both ``null`` for a route-keyed thread).
    """

    items: list[ConversationRecordView]
    total: int
    page_size: int
    next_cursor: str | None
    order: TranscriptOrder
    examined: int
    truncated: bool
    unreadable: int = 0
    person_id: str | None
    person_addresses: list[PersonAddress] | None


class MessageSearchEnvelope(BaseModel):
    """A page of a route's message-search matches (whole for the route's owner, else the caller_view subset).

    ``next_cursor`` is ``null`` on the last page; ``examined`` counts the records this page looked at;
    ``truncated`` is ``true`` when the scan spent its budget before the page filled, so more matches may lie
    past ``next_cursor``; ``unreadable`` counts the scanned members whose row was gone or unparseable,
    omitted from the results.
    """

    items: list[ConversationRecordView]
    total: int
    page_size: int
    next_cursor: str | None
    examined: int
    truncated: bool
    unreadable: int = 0


class FailedConversationsEnvelope(BaseModel):
    """The answer records whose delivery ended ``failed`` on the routes the caller reads.

    A record of a route the caller owns is whole, any other the caller_view subset.

    ``unreadable`` counts the indexed failed members whose row was gone or unparseable, omitted from
    the list.
    """

    items: list[ConversationRecordView]
    total: int
    unreadable: int = 0


class RouteRemoveResult(BaseModel):
    """A conversation route removal.

    ``removed`` says whether THIS call removed the routing row (``false`` when only an owed index
    reclamation was completed).
    """

    removed: bool
    route_name: str


class ThreadDeleteResult(BaseModel):
    """A thread forget. ``removed`` counts the answer records this call deleted.

    ``states_erased`` counts the thread-subject declared-state records this call forgot across the
    routes the thread spans (0 when the states feature is off or the thread held no declared state).
    """

    removed: int
    route_name: str
    thread_id: str
    states_erased: int


class PersonDeleteResult(BaseModel):
    """A person erase.

    ``removed`` counts the answer records deleted across the person's routes: in its aggregated thread, in
    the aggregated thread of every person it absorbed by a link, and in every route thread the erase
    cleared (one only the person and the persons it absorbed wrote in); ``erased`` says whether THIS call
    removed the person row. ``states_erased`` counts
    the declared-state records this call forgot — the person's own (``person``-subject) and its aggregated
    thread's (``thread``-subject) memory, the same for every absorbed person, and the ``thread``-subject
    memory of each route thread the erase cleared. ``absorbed_person_ids`` lists, sorted, the ids of the
    persons it absorbed that this call cleared (``[]`` when it absorbed none, or when its row was already
    gone): run traces keyed by those ids are the operator's to delete, and nothing else names them once the
    erase has finished.
    """

    person_id: str
    removed: int
    erased: bool
    states_erased: int
    absorbed_person_ids: list[str]


class PersonLocaleSetResult(BaseModel):
    """A person's stored locale write: the person and the locale it now holds, ``None`` when cleared."""

    person_id: str
    locale: str | None


class ThreadMessageAck(BaseModel):
    """The stored id of an operator message sent by hand into a thread."""

    message_id: str
    thread_id: str


class MessageReactionAck(BaseModel):
    """An emoji the channel put on a participant's message."""

    reacted: bool


class ThreadModeView(BaseModel):
    """A thread's control mode and where it comes from.

    ``thread_id`` is the conversation the asked thread stands for now. ``source`` is
    ``thread`` for a per-thread override or ``route`` for the route default.
    """

    thread_id: str
    mode: ConversationMode
    source: ModeSource


class ThreadModeSetResult(BaseModel):
    """A per-thread mode override write; ``source`` is always ``thread``."""

    route_name: str
    thread_id: str
    mode: ConversationMode
    source: ModeSource


class ConversationConfigListEnvelope(BaseModel):
    """A page of per-target conversation configs with the total count.

    ``unreadable`` counts the indexed configs whose row was gone or unparseable, so a shorter page is a
    truthful count and never a silent cut.
    """

    items: list[TargetConversationConfig]
    total: int
    unreadable: int = 0


class ConversationConfigSetResult(BaseModel):
    """The created/replaced per-target conversation config."""

    created: bool
    target_kind: ConversationTargetKind
    target_name: str
    config: TargetConversationConfig


class ConversationConfigDeleteResult(BaseModel):
    """A per-target conversation config removal."""

    removed: bool
    target_kind: ConversationTargetKind
    target_name: str
