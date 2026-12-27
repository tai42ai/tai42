"""Response models for the interactions operations: interaction actions, windows and pending interactions."""

from __future__ import annotations

from pydantic import BaseModel, JsonValue
from tai42_contract.interactions.models import AnswerFormat, MediaItem


class InteractionActionResult(BaseModel):
    """A single interaction terminal result: the id and its new ``status``.

    ``answered`` for the answer door, ``cancelled`` for the cancel door.
    """

    interaction_id: str
    status: str


class InteractionFrame(BaseModel):
    """One pending question's client add-frame (the paged list door and the live tail share it).

    ``format_payload`` is the verifier-stripped, otherwise-open payload (``null``
    when the question carries none). ``server_verified`` rides ONLY when a
    verifier was stripped; ``channel``/``recipient``/``origin``/``audience``/
    ``media``/``payload``/``time_zone`` ride only when the question set them (absent otherwise).
    ``payload`` is a structured ask's question, rendered whole. ``time_zone`` is the zone an
    answer's clock time without an offset is read in.
    """

    interaction_id: str
    group_id: str
    question: str
    answer_format: AnswerFormat
    format_payload: JsonValue
    created_at: str
    timeout_at: str
    sensitive: bool
    server_verified: bool | None = None
    channel: str | None = None
    recipient: str | None = None
    origin: str | None = None
    audience: str | None = None
    media: list[MediaItem] | None = None
    payload: dict[str, JsonValue] | None = None
    time_zone: str | None = None


class UnreadableInteraction(BaseModel):
    """A pending question whose stored record cannot be read, so no list shows it: ``error`` says why.

    It is never answered, and its expiry does not end it: it stays until it is cancelled by its id.
    """

    interaction_id: str
    group_id: str
    error: str


class InteractionWindow(BaseModel):
    """One page of pending questions.

    ``truncated`` is always false (the pending index is the whole set, sliced in
    memory); ``next_cursor`` is ``null`` on the last page. ``unreadable`` names, on every page, the
    pending questions left out of the items and the total because they cannot be read.
    """

    items: list[InteractionFrame]
    total: int
    page_size: int
    next_cursor: str | None
    truncated: bool
    unreadable: list[UnreadableInteraction] = []


class PendingInteraction(BaseModel):
    """One parked (async) ask on the audit surface.

    ``channel``/``recipient``/``audience``/``thread_id``/``expiry_at`` are
    nullable (a park may carry none); ``question`` is truncated to a preview.
    """

    interaction_id: str
    group_id: str
    question: str
    channel: str | None = None
    recipient: str | None = None
    audience: str | None = None
    thread_id: str | None = None
    expiry_at: str | None = None
    created_at: str
    mode: str


class PendingInteractionListing(BaseModel):
    """The parked-interactions audit body.

    The bounded (and, for a restricted caller, audience-filtered) slice plus its
    ``count``; ``unreadable`` names the scanned parks left out of both because they cannot be read.
    """

    items: list[PendingInteraction]
    count: int
    unreadable: list[UnreadableInteraction] = []
