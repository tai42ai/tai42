"""Thread read doors, plus their paging maths and filter parsers.

Route thread listing, single-thread transcript (route-keyed and linked-person aggregate),
route message search and the failed-delivery listing.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from tai42_contract.conversations import ConversationRoute, PersonAddress

from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.person_thread import listed_person
from tai42_skeleton.conversations.record_pages import TRANSCRIPT_ORDERS, RouteSearchPosition, TranscriptPage
from tai42_skeleton.conversations.thread_ids import (
    PERSON_THREAD_PREFIX,
    PersonThreadId,
    RouteThreadId,
    ThreadIdError,
    parse_thread_id,
)
from tai42_skeleton.operations._paging import page_limit, read_cursor
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.conversations import (
    FailedConversationsEnvelope,
    MessageSearchEnvelope,
    ThreadSummaryEnvelope,
    TranscriptEnvelope,
)
from tai42_skeleton.ownership.check import records_in_reach
from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition

from .backend import _require_backend, _thread_not_found
from .models import (
    DEFAULT_THREAD_PAGE_SIZE,
    MAX_THREAD_PAGE_SIZE,
    MessageSearchQuery,
    ThreadListQuery,
    TranscriptQuery,
)
from .record_reach import (
    addressed_to_the_acting_principal,
    addresses_on,
    reads_route,
    record_view,
    routes_in_reach,
)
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
    cut: it may be short or empty while its ``next_cursor`` goes on to the threads not looked at
    yet. An unknown ``status`` is a loud 400.

    A route not in the caller's reach is the one 404 whether the name routes or not, a
    disabled one a sharee reads a 409; a ``cursor`` no page of a listing returned is a 400.
    Over HTTP, a ``page_size`` that is no integer or below 1 is a 422 naming it; as a tool
    call, one below 1 is a 400. Returns
    ``{"items", "total", "page_size", "next_cursor", "examined", "truncated", "unreadable"}``,
    where ``total`` counts the route's indexed threads for an unfiltered listing, or the matches
    this page found for a filtered one, ``next_cursor`` is ``None`` on the last page,
    ``examined`` counts the threads this page looked at, and ``unreadable`` those with no
    readable record.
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
        "examined": listed.examined,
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
    scan budget answers ``truncated: true`` LOUDLY and its ``next_cursor`` goes on to the
    records not looked at yet. A filtered read — by ``q``, or a linked program's read of a person
    thread, below — that matched nothing is an EMPTY page, never the unknown-thread 404: that 404
    is gated on an UNFILTERED read, so under ``q`` an unknown route-keyed thread reads as an EMPTY
    page too.

    The thread is read by the route's readers, decided by the one check as the route's own read
    is (its owner, and its sharees while it is enabled), and on an api-door route by the
    principal a route-keyed thread's address names. The route's owner reads whole records;
    every other reader the caller-safe projection, which withholds the internal detail of the
    route key's run. A linked person's thread is read under an api-door route also by a linked
    program: the principal one of the person's addresses on that route names. It reads, of that
    route's records, those addressed to it — its messages and the replies to them — as the
    caller-safe projection, through the same BOUNDED scan as ``q``. Anyone else, the route
    unknown or not, meets the one check's 404, and a sharee reading a disabled route its 409.

    A thread that is absent or keyed to another route answers the uniform thread not-found. A
    ``cursor`` no page returned is a 400. Over HTTP, a query the door's model refuses (a missing
    or blank ``thread_id``, a ``page_size`` that is no integer or below 1, an unknown ``order``)
    is a 422 naming its members; as a tool call, a blank ``thread_id``, a ``page_size`` below 1 or
    an unknown ``order`` is a 400.

    A thread the index still holds but whose rows have expired under the retention TTL is
    NOT that 404: it reads as an empty page carrying the indexed ``total``, until the prune
    pass reclaims the members and the thread becomes unknown.

    A person thread opens on every route it is listed on, whoever the person has become: after an
    unlink, and after a link that merged the person into another.

    Returns ``{"items", "total", "page_size", "next_cursor", "order", "examined", "truncated",
    "unreadable", "person_id", "person_addresses"}``, where ``total`` counts the thread's indexed
    records for an unfiltered read, or the matches this page of a filtered read found,
    ``next_cursor`` is ``None`` on the last page, ``examined`` counts the records this page looked
    at (on a linked program's page, those of its own it found), ``truncated`` is set when a
    filtered read spent its scan budget before the page filled, ``unreadable`` counts the members
    met whose row was gone or unparseable, ``person_id`` names who the person of a person thread
    is now, and ``person_addresses`` holds that person's addresses on the routes the caller reads,
    empty for a reader of none (both ``None`` for a route-keyed thread).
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
    keyed = [parsed.client_address] if isinstance(parsed, RouteThreadId) and parsed.route_name == route_name else []
    await reads_route(route, keyed)
    transcript, unreadable = await manager.records.list_thread_records(
        route_name, thread_id, limit=limit, after=after, newest_first=order == "desc", q=needle
    )
    # An unknown/expired thread reads as total==0. Under a ``q`` search total is the MATCH
    # count, so an unfiltered read alone turns an empty index into the uniform 404; a search
    # that found nothing in a thread that exists returns an empty page.
    if needle is None and transcript.total == 0:
        raise _thread_not_found(thread_id)
    return _transcript_response(
        transcript,
        {route_name: route},
        limit=limit,
        order=order,
        unreadable=unreadable,
        person_id=None,
        person_addresses=None,
    )


def _transcript_response(
    transcript: TranscriptPage,
    routes: dict[str, ConversationRoute],
    *,
    limit: int,
    order: str,
    unreadable: int,
    person_id: str | None,
    person_addresses: list[PersonAddress] | None,
) -> dict[str, Any]:
    """Build the shared transcript page shape both the route-keyed and aggregated-person reads return.

    ``routes`` holds every route the page's records were written on, each record projected
    against its own. ``unreadable`` counts the members whose row was gone or unparseable,
    omitted from the page. ``person_id`` and ``person_addresses`` are the linked person of a person
    thread and its addresses as the caller reads them, ``None`` for a route-keyed thread.
    """
    return {
        "items": [record_view(record, routes[record.route_name]) for record in transcript.records],
        "total": transcript.total,
        "page_size": limit,
        "next_cursor": transcript.next.to_token() if transcript.next is not None else None,
        "order": order,
        "examined": transcript.examined,
        "truncated": transcript.truncated,
        "unreadable": unreadable,
        "person_id": person_id,
        "person_addresses": None
        if person_addresses is None
        else [address.model_dump(mode="json") for address in person_addresses],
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

    A reader of ``route_name`` through the one check reads the stored messages of the thread
    ``person_id`` names, merged across the routes it is listed on that the caller reads, whoever the
    person has become. On an api-door route the principal one of the person's addresses on it names
    reads that route's leg alone, cut to the records addressed to it; ``examined`` then counts those
    it found, never the ones passed over, which are another principal's. Anyone else meets the one
    check's refusal (out of reach, unknown or not, the one 404; a disabled route a sharee reads a
    409), whether the person exists or not.

    To a reader, an unknown person, or a route the thread is not listed on, is the uniform thread
    not-found, and so is an empty aggregate of an unfiltered read; an empty filtered read, by ``q``
    or by the principal's addresses, is an empty page.
    """
    route = await _route_named(route_name)
    listed = await listed_person(manager.persons, person_id)
    held = [] if listed is None else [row.address for row in listed.person.addresses if route_name in row.routes]
    reader = await reads_route(route, held)
    if listed is None or route_name not in listed.routes:
        raise _thread_not_found(thread_id)
    if not reader:
        transcript, unreadable = await manager.records.list_person_thread_records(
            [route_name],
            thread_id,
            limit=limit,
            after=after,
            newest_first=order == "desc",
            q=q,
            keep=addressed_to_the_acting_principal(route),
        )
        return _transcript_response(
            dataclasses.replace(transcript, examined=len(transcript.records)),
            {route_name: route},
            limit=limit,
            order=order,
            unreadable=unreadable,
            person_id=listed.person.person_id,
            person_addresses=[],
        )
    reached = await routes_in_reach(manager, listed.routes)
    transcript, unreadable = await manager.records.list_person_thread_records(
        list(reached), thread_id, limit=limit, after=after, newest_first=order == "desc", q=q
    )
    if q is None and transcript.total == 0:
        raise _thread_not_found(thread_id)
    return _transcript_response(
        transcript,
        reached,
        limit=limit,
        order=order,
        unreadable=unreadable,
        person_id=listed.person.person_id,
        person_addresses=addresses_on(listed.person, reached),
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
    LOUDLY, never a silent cut, and its ``next_cursor`` goes on to the records not looked at yet.

    A route not in the caller's reach is the one 404 whether the name routes or not, a disabled
    one a sharee reads a 409; a ``cursor`` no page returned is a 400. Over HTTP, a query the
    door's model refuses (a missing or blank ``q``, a ``page_size`` that is no integer or below
    1) is a 422 naming its members; as a tool call, a blank ``q`` or a ``page_size`` below 1 is
    a 400. Returns
    ``{"items", "total", "page_size", "next_cursor", "examined", "truncated", "unreadable"}``,
    where ``total`` is the matches this page found, ``next_cursor`` is ``None`` on the last page,
    ``examined`` counts the records this page looked at and ``unreadable`` those whose row was gone
    or unparseable.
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
        "examined": found.examined,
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
    reached = dict(await records_in_reach(routes.items()))
    listing = await manager.records.list_by_status(frozenset({DeliveryStatus.FAILED}))
    items = [
        record_view(record, reached[record.route_name]) for record in listing.items if record.route_name in reached
    ]
    return {"items": items, "total": len(items), "unreadable": listing.unreadable}
