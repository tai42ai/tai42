"""Thread read doors, plus their paging maths and filter parsers.

Route thread listing, single-thread transcript (route-keyed and linked-person aggregate),
route message search and the failed-delivery listing.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.person_thread import person_routes
from tai42_skeleton.conversations.record_pages import TRANSCRIPT_ORDERS, RouteSearchPosition, TranscriptPage
from tai42_skeleton.conversations.thread_ids import (
    PERSON_THREAD_PREFIX,
    PersonThreadId,
    RouteThreadId,
    ThreadIdError,
    parse_thread_id,
)
from tai42_skeleton.conversations.turn.route_identity import ROUTE_FEATURE
from tai42_skeleton.operations import BadRequestError, NotFoundError, operation
from tai42_skeleton.operations._paging import page_limit, read_cursor
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.conversations import (
    FailedConversationsEnvelope,
    MessageSearchEnvelope,
    ThreadSummaryEnvelope,
    TranscriptEnvelope,
)
from tai42_skeleton.ownership import records_in_reach
from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition

from .backend import _require_backend, _thread_not_found
from .models import (
    DEFAULT_THREAD_PAGE_SIZE,
    MAX_THREAD_PAGE_SIZE,
    MessageSearchQuery,
    ThreadListQuery,
    TranscriptQuery,
)
from .record_reach import assert_record_reader, record_view
from .routes import _route_in_reach, _route_named, _validate_route_name


def _parse_thread_cursor(cursor: str | None) -> SortedSetPosition | None:
    """The place in a route's or a thread's index a page continues after; a token no page returned is a 400."""
    return read_cursor(cursor, SortedSetPosition.from_token)


def _parse_status_filter(status: str | None):
    """Parse the delivery-status set a thread listing filters on, validated against the enum.

    An unknown value is a loud 400, never a silent-ignore. A blank/absent value is no filter.
    """
    if status is None or not status.strip():
        return None
    from tai42_skeleton.conversations.models import DeliveryStatus

    valid = {member.value for member in DeliveryStatus}
    if status not in valid:
        raise BadRequestError(f"status must be one of {sorted(valid)}: {status!r}")
    return frozenset({DeliveryStatus(status)})


def _parse_address_filter(address: str | None) -> str | None:
    """Parse the client-address substring a thread listing filters on.

    A blank/absent value is no filter; otherwise the trimmed substring, matched literally
    against the thread-id suffix.
    """
    if address is None:
        return None
    trimmed = address.strip()
    return trimmed or None


@operation(
    summary="List a conversation route's threads",
    tags=["conversations"],
    errors=[BadRequestError, NotSupportedError, *USE_ERRORS],
    request_model=ThreadListQuery,
    response_model=ThreadSummaryEnvelope,
)
async def list_conversation_threads(
    route_name: str,
    cursor: str | None = None,
    page_size: int = DEFAULT_THREAD_PAGE_SIZE,
    status: str | None = None,
    address: str | None = None,
) -> dict[str, Any]:
    """The threads of ``route_name``, newest activity first, one page at a time after ``cursor``.

    The listing is the route's readers', decided by the one check as the route's own read is:
    its owner, and its sharees while it is enabled. Each item carries ``thread_id``,
    ``client_address``, ``message_count`` and ``last_delivery_status`` summarized from the
    thread's newest readable record, plus ``last_activity_at`` — the route index's own score,
    which is what this listing SORTS by, so the moment shown and the position it is shown in
    always agree. That score is stamped when a record is created and again when its turn
    completes; a later delivery transition on the same record moves the record's
    ``updated_at`` but not the thread's activity.

    ``status`` (one of the delivery-status vocabulary) keeps only threads whose summary status
    matches; ``address`` keeps only threads whose id client-address suffix contains that
    substring. Neither has a direct index — the per-status indexes are GLOBAL over
    ``message_id``s, not per-route thread ids — so a filter is a BOUNDED app-side post-scan
    and a page that spent its scan budget answers ``truncated: true`` LOUDLY, never a silent
    cut. An unknown ``status`` is a loud 400.

    A route not in the caller's reach is the one 404 whether the name routes or not, a
    disabled one a sharee reads a 409; a ``cursor`` no page of a listing returned is a 400.
    Over HTTP, a ``page_size`` that is no integer or below 1 is a 422 naming it; as a tool
    call, one below 1 is a 400. Returns
    ``{"items", "total", "page_size", "next_cursor", "truncated", "unreadable"}``, where
    ``total`` counts the route's indexed threads for an unfiltered listing, or the matches the
    bounded scan found for a filtered one, ``next_cursor`` is ``None`` on the last page, and
    ``unreadable`` counts the threads with no readable record.
    """
    _validate_route_name(route_name)
    manager = _require_backend()
    await _route_in_reach(route_name)
    limit = page_limit(page_size, max_page_size=MAX_THREAD_PAGE_SIZE)
    after = _parse_thread_cursor(cursor)
    status_filter = _parse_status_filter(status)
    address_filter = _parse_address_filter(address)
    listed, unreadable = await manager.records.list_route_threads(
        route_name, limit=limit, after=after, status=status_filter, address=address_filter
    )
    items = [
        {
            "thread_id": thread.thread_id,
            "client_address": thread.client_address,
            "last_activity_at": thread.last_activity_at,
            "message_count": thread.message_count,
            "last_delivery_status": thread.last_delivery_status.value,
        }
        for thread in listed.threads
    ]
    return {
        "items": items,
        "total": listed.total,
        "page_size": limit,
        "next_cursor": listed.next.to_token() if listed.next is not None else None,
        "truncated": listed.truncated,
        "unreadable": unreadable,
    }


@operation(
    summary="Read a conversation thread's transcript",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError, *USE_ERRORS],
    request_model=TranscriptQuery,
    response_model=TranscriptEnvelope,
)
async def get_conversation_thread(
    route_name: str,
    thread_id: str,
    cursor: str | None = None,
    page_size: int = DEFAULT_THREAD_PAGE_SIZE,
    order: str = "asc",
    q: str | None = None,
) -> dict[str, Any]:
    """One thread's records under ``route_name``, one page at a time after ``cursor``.

    ``order`` picks the direction: ``asc`` (the default) reads the transcript oldest first,
    ``desc`` reads it newest first, which is the order a live tail wants because the first page
    then always holds the latest messages. Each page continues after the cursor's place in that
    order, so a message written between two reads moves no later page.

    ``q`` filters to records whose inbound text or answer contains that substring — a BOUNDED
    scan (the searched text lives inside the record content blob), so a page that spent its
    scan budget answers ``truncated: true`` LOUDLY. A ``q`` read never answers the unknown-thread
    404: that 404 below is gated on an UNFILTERED read, so under ``q`` an unknown thread and one
    that matched nothing alike read as an EMPTY page.

    The thread is read by the route's readers, decided by the one check as the route's own read
    is (its owner, and its sharees while it is enabled), and on an api-door route by the
    principal a route-keyed thread's address names. The route's owner reads whole records;
    every other reader the caller-safe projection, which withholds the internal detail of the
    route key's run. Anyone else, the route unknown or not, meets the one check's 404, and a
    sharee reading a disabled route its 409. A thread that is absent or keyed to another route answers the uniform
    thread not-found. A ``cursor`` no page returned is a 400. Over HTTP, a query the door's model refuses
    (a missing or blank ``thread_id``, a ``page_size`` that is no integer or below 1, an unknown
    ``order``) is a 422 naming its members; as a tool call, a blank ``thread_id``, a ``page_size``
    below 1 or an unknown ``order`` is a 400.

    A thread the index still holds but whose rows have expired under the retention TTL is
    NOT that 404: it reads as an empty page carrying the indexed ``total``, until the prune
    pass reclaims the members and the thread becomes unknown.

    Returns ``{"items", "total", "page_size", "next_cursor", "order", "truncated",
    "unreadable", "person_id"}``, where ``total`` counts the thread's indexed records for an
    unfiltered read, or the matches a bounded ``q`` scan found, ``next_cursor`` is ``None`` on the
    last page, ``unreadable`` counts the members whose row was gone or unparseable, and
    ``person_id`` names the linked person of a person thread (``None`` for a route-keyed thread).
    """
    _validate_route_name(route_name)
    if not thread_id.strip():
        raise BadRequestError("thread_id must be a non-blank thread identifier")
    if order not in TRANSCRIPT_ORDERS:
        raise BadRequestError(f"order must be one of {list(TRANSCRIPT_ORDERS)}, got {order!r}")
    limit = page_limit(page_size, max_page_size=MAX_THREAD_PAGE_SIZE)
    after = _parse_thread_cursor(cursor)
    needle = q if (q is not None and q.strip()) else None
    manager = _require_backend()
    try:
        parsed = parse_thread_id(thread_id)
    except ThreadIdError:
        # A person-form id naming no person is the uniform not-found; any other id outside the
        # grammar reads as a route-keyed thread the index does not hold.
        if thread_id.startswith(PERSON_THREAD_PREFIX):
            await _route_in_reach(route_name)
            raise _thread_not_found(thread_id) from None
        parsed = None
    if isinstance(parsed, PersonThreadId):
        return await _read_person_thread(
            manager,
            route_name,
            thread_id,
            parsed.person_id,
            limit=limit,
            after=after,
            order=order,
            q=needle,
        )
    route = await _route_named(route_name)
    # An id outside the grammar, or keyed to another route, names no reader beyond the route's.
    own_address = (
        parsed.client_address if isinstance(parsed, RouteThreadId) and parsed.route_name == route_name else None
    )
    await assert_record_reader(route, own_address)
    transcript, unreadable = await manager.records.list_thread_records(
        route_name, thread_id, limit=limit, after=after, newest_first=order == "desc", q=needle
    )
    # An unknown/expired thread reads as total==0. Under a ``q`` search total is the MATCH
    # count, so an unfiltered read alone turns an empty index into the uniform 404; a search
    # that found nothing in a thread that exists returns an empty page.
    if needle is None and transcript.total == 0:
        raise _thread_not_found(thread_id)
    return _transcript_response(
        transcript, {route_name: route}, limit=limit, order=order, unreadable=unreadable, person_id=None
    )


def _transcript_response(
    transcript: TranscriptPage,
    routes: dict[str, ConversationRoute],
    *,
    limit: int,
    order: str,
    unreadable: int,
    person_id: str | None,
) -> dict[str, Any]:
    """Build the shared transcript page shape both the route-keyed and aggregated-person reads return.

    ``routes`` holds every route the page's records were written on, each record projected
    against its own. ``unreadable`` counts the members whose row was gone or unparseable,
    omitted from the page. ``person_id`` is the linked person a person thread aggregates,
    ``None`` for a route-keyed thread.
    """
    return {
        "items": [record_view(record, routes[record.route_name]) for record in transcript.records],
        "total": transcript.total,
        "page_size": limit,
        "next_cursor": transcript.next.to_token() if transcript.next is not None else None,
        "order": order,
        "truncated": transcript.truncated,
        "unreadable": unreadable,
        "person_id": person_id,
    }


async def _read_person_thread(
    manager: BaseConversationsManager,
    route_name: str,
    thread_id: str,
    person_id: str,
    *,
    limit: int,
    after: SortedSetPosition | None,
    order: str,
    q: str | None = None,
) -> dict[str, Any]:
    """Return one page of a LINKED person's AGGREGATED transcript, keyed by ``bridge:@person:{person_id}``.

    The merged history across the routes the person has written under that the caller reads.
    A person thread names no principal, so the route's readers alone read it: the supplied
    ``route_name`` is read through the one check (out of reach, unknown or not, the one 404; a
    disabled one a sharee reads a 409) and must be one of the person's routes, while the fetch
    spans the indexes of every route of the person the caller reaches. A target mismatch, an
    unknown person, or a route the person never wrote under answers the uniform thread
    not-found. An empty aggregate is that 404 for an unfiltered read; under a ``q`` search it
    is an empty page (the person is real, the search simply matched nothing).
    """
    route = await _route_in_reach(route_name)
    person = await manager.persons.get_by_id(person_id)
    if (
        person is None
        or (route.target_kind, route.target_name) != (person.target_kind, person.target_name)
        or route_name not in person_routes(person)
    ):
        raise _thread_not_found(thread_id)
    stored = [(name, await manager.get_route(name)) for name in sorted(person_routes(person))]
    reached = dict(
        await records_in_reach(
            ((name, stored_route) for name, stored_route in stored if stored_route is not None), feature=ROUTE_FEATURE
        )
    )
    transcript, unreadable = await manager.records.list_person_thread_records(
        list(reached), thread_id, limit=limit, after=after, newest_first=order == "desc", q=q
    )
    if q is None and transcript.total == 0:
        raise _thread_not_found(thread_id)
    return _transcript_response(
        transcript, reached, limit=limit, order=order, unreadable=unreadable, person_id=person_id
    )


@operation(
    summary="Search a conversation route's messages",
    tags=["conversations"],
    errors=[BadRequestError, NotSupportedError, *USE_ERRORS],
    request_model=MessageSearchQuery,
    response_model=MessageSearchEnvelope,
)
async def search_conversation_messages(
    route_name: str, q: str, cursor: str | None = None, page_size: int = DEFAULT_THREAD_PAGE_SIZE
) -> dict[str, Any]:
    """Return every record on ``route_name`` whose inbound text or answer contains ``q``, one page at a time.

    Across ALL the route's threads.
    The search is the route's readers', decided by the one check as the route's own read is: its
    owner, and its sharees while it is enabled. The route's owner reads whole records, a sharee
    the caller-safe projection, as the transcript serves them. ``q`` is REQUIRED and non-blank.
    There is no per-route record index, so the search is a BOUNDED nested scan of the route's
    threads and their records; a page that spent its scan budget answers ``truncated: true``
    LOUDLY, never a silent cut.

    A route not in the caller's reach is the one 404 whether the name routes or not, a disabled
    one a sharee reads a 409; a ``cursor`` no page returned is a 400. Over HTTP, a query the
    door's model refuses (a missing or blank ``q``, a ``page_size`` that is no integer or below
    1) is a 422 naming its members; as a tool call, a blank ``q`` or a ``page_size`` below 1 is
    a 400. Returns
    ``{"items", "total", "page_size", "next_cursor", "truncated", "unreadable"}``, where ``total``
    is the matches the bounded scan found, ``next_cursor`` is ``None`` on the last page and
    ``unreadable`` counts the scanned members whose row was gone or unparseable.
    """
    _validate_route_name(route_name)
    if not q.strip():
        raise BadRequestError("q must be a non-blank search string")
    manager = _require_backend()
    route = await _route_in_reach(route_name)
    limit = page_limit(page_size, max_page_size=MAX_THREAD_PAGE_SIZE)
    after = read_cursor(cursor, RouteSearchPosition.from_token)
    found, unreadable = await manager.records.search_route_messages(route_name, limit=limit, after=after, q=q)
    return {
        "items": [record_view(record, route) for record in found.records],
        "total": found.total,
        "page_size": limit,
        "next_cursor": found.next.to_token() if found.next is not None else None,
        "truncated": found.truncated,
        "unreadable": unreadable,
    }


@operation(
    summary="List failed conversation deliveries",
    tags=["conversations"],
    errors=[NotSupportedError],
    response_model=FailedConversationsEnvelope,
)
async def list_failed_conversations() -> dict[str, Any]:
    """List the answer records whose delivery ended ``failed`` on the routes the caller reads.

    The caller's reach, decided by the one check as the routes listing decides it: its own
    routes, and the enabled routes shared with it. A record of a route the caller owns is served
    whole, one of a route shared with it as the caller-safe projection; a record of a route no
    routing row names is no route's content and is left out. Returns
    ``{"items", "total", "unreadable"}``, where ``unreadable`` counts the indexed failed members whose
    row was gone or unparseable.
    """
    manager = _require_backend()
    from tai42_skeleton.conversations.models import DeliveryStatus

    routes, _ = await manager.list_routes()
    reached = dict(await records_in_reach(routes.items(), feature=ROUTE_FEATURE))
    listing = await manager.records.list_by_status(frozenset({DeliveryStatus.FAILED}))
    items = [
        record_view(record, reached[record.route_name]) for record in listing.items if record.route_name in reached
    ]
    return {"items": items, "total": len(items), "unreadable": listing.unreadable}
