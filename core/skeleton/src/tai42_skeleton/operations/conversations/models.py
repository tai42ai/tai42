"""Request/query/body DTOs and paging constants for the conversation-route doors."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from tai42_contract.conversations import ConversationMode

from tai42_skeleton.conversations.record_pages import TranscriptOrder

#: The largest page either thread read door serves. A larger ``page_size`` is capped to it —
#: valid data, not an error — so one read can never ask for an unbounded slice.
MAX_THREAD_PAGE_SIZE = 200

#: The page every thread read door serves when a caller names no ``page_size``.
DEFAULT_THREAD_PAGE_SIZE = 50


class ThreadWindowQuery(BaseModel):
    """The ``?cursor=``/``?page_size=`` window every thread read door takes."""

    cursor: str | None = Field(default=None, description="The next_cursor of a prior page; the first page has none.")
    page_size: int = Field(
        default=DEFAULT_THREAD_PAGE_SIZE,
        ge=1,
        description=f"Items per page. A larger value is capped to {MAX_THREAD_PAGE_SIZE}, never refused.",
    )


class ThreadListQuery(ThreadWindowQuery):
    """The thread listing's optional filters on top of the shared window.

    Both are a BOUNDED app-side post-scan (no per-route+status index), so a filtered page may
    report ``truncated``.
    """

    status: str | None = Field(
        default=None,
        description="Keep only threads whose newest record's delivery_status is this one "
        "(validated against the delivery-status vocabulary; an unknown value is a 400).",
    )
    address: str | None = Field(
        default=None,
        description="Keep only threads whose id client-address suffix contains this substring.",
    )


class TranscriptQuery(ThreadWindowQuery):
    """The transcript door's query on top of the shared window.

    ``thread_id`` is REQUIRED and holds at least one non-whitespace character — a client generated
    without it calls the door with no thread to read, and a blank one names no thread. It rides the
    query because it carries the api door's percent-encoded ``{principal}/{end user}`` address, which
    no path spelling round-trips; a query value is decoded exactly once.
    """

    thread_id: str = Field(min_length=1, pattern=r"\S", description="The thread to read, as the send door returned it.")
    order: TranscriptOrder = Field(
        default="asc",
        description="``asc`` reads the transcript oldest first; ``desc`` is the live-tail order.",
    )
    q: str | None = Field(
        default=None,
        description="Optional text filter — keep only records whose inbound text or answer "
        "contains this substring (a BOUNDED scan, so a filtered page may report ``truncated``).",
    )


class MessageSearchQuery(ThreadWindowQuery):
    """The route-scoped message-search door's query.

    ``q`` is REQUIRED and holds at least one non-whitespace character; the search is a BOUNDED scan
    across the route's threads, so a page may report ``truncated``.
    """

    q: str = Field(min_length=1, pattern=r"\S", description="The text to search the route's records for.")


class ThreadModeQuery(BaseModel):
    """The mode read door's ``?thread_id=`` query.

    ``thread_id`` is REQUIRED and holds at least one non-whitespace character: a blank one names no thread.
    """

    thread_id: str = Field(
        min_length=1, pattern=r"\S", description="The thread whose mode to read, as the route's listing shows it."
    )


class ThreadDeleteQuery(BaseModel):
    """The thread-delete door's ``?thread_id=&force=`` query.

    ``thread_id`` is REQUIRED and holds at least one non-whitespace character — a client generated
    without it calls the door with no thread to forget, and a blank one names no thread. ``force``
    closes a route-opened session while a turn runs or waits or work is open.
    """

    thread_id: str = Field(
        min_length=1, pattern=r"\S", description="The thread to forget, as the send door returned it."
    )
    force: bool = Field(
        default=False,
        description="Close the thread's route-opened session even while a turn runs or waits or work is open.",
    )


class ThreadMessageSend(BaseModel):
    """The operator-send door's JSON body.

    ``thread_id`` and ``text`` are required and hold at least one non-whitespace character; the
    remaining fields are optional richer-send forms delivered alongside ``text``. The ``schema``
    attribute is suffixed to avoid shadowing a ``BaseModel`` member; the wire key stays ``schema``
    via the alias.

    Spec metadata only — the door parses this body at the HTTP edge.
    """

    model_config = ConfigDict(populate_by_name=True)

    thread_id: str = Field(
        min_length=1, pattern=r"\S", description="The thread to send into, as the send door returned it."
    )
    text: str = Field(min_length=1, pattern=r"\S", description="The message text to send.")
    address: str | None = Field(
        default=None,
        description="Where the thread's conversation is a linked person's, the person address to target; "
        "omitted, the target is where the person last wrote from.",
    )
    media: list[dict[str, JsonValue]] | None = Field(
        default=None, description="Display media items delivered alongside the text."
    )
    template: dict[str, JsonValue] | None = Field(
        default=None, description="A pre-approved out-of-window template to deliver."
    )
    options: list[dict[str, JsonValue]] | None = Field(
        default=None, description="Flat tappable option objects — reply or link actions."
    )
    schema_: dict[str, JsonValue] | None = Field(
        default=None,
        alias="schema",
        description="An ask-less form's answer schema; the channel renders ``text`` as the prompt.",
    )
    location: dict[str, JsonValue] | None = Field(
        default=None, description="A shared map pin ``{latitude, longitude, name?, address?}``."
    )
    sections: list[dict[str, JsonValue]] | None = Field(
        default=None, description="Titled groups of tappable reply rows — the sectioned options alternative."
    )
    header: dict[str, JsonValue] | None = Field(
        default=None, description="A media header composing an interactive message."
    )
    footer: str | None = Field(default=None, description="A trailing line composing an interactive message.")
    time_zone: str | None = Field(
        default=None,
        description="The time zone of the people a ``schema`` form is sent to, an IANA key.",
    )


class ThreadModeSet(BaseModel):
    """The mode-set door's JSON body ``{thread_id, mode}``.

    ``thread_id`` holds at least one non-whitespace character and ``mode`` is one of the
    control-mode vocabulary.

    Spec metadata only — the door parses this body at the HTTP edge.
    """

    thread_id: str = Field(
        min_length=1, pattern=r"\S", description="The thread whose mode override to set, as the send door returned it."
    )
    mode: ConversationMode = Field(description="The control mode to set: ``agent`` or ``manual``.")


class MessageReactionSend(BaseModel):
    """The message-reaction door's JSON body ``{emoji}``.

    ``emoji`` holds at least one non-whitespace character.

    Spec metadata only — the door parses this body at the HTTP edge.
    """

    emoji: str = Field(
        min_length=1,
        pattern=r"\S",
        description="The emoji to put, as the channel takes it: a character, or a name where the channel names its "
        "emoji.",
    )
