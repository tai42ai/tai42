"""The ask's budget/deadline and callback-ticket computation.

Derives the stored deadline and the monotonic answer-wait deadline, and mints the callback
ticket + URL when an external/channel ask forces one.
"""

from __future__ import annotations

import asyncio
import math
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from tai42_skeleton.interactions.settings import InteractionsSettings, callback_url_prefix
from tai42_skeleton.settings.public_base_url import PUBLIC_BASE_URL_SETTING


@dataclass(frozen=True)
class DeadlineWindow:
    """The ask's time window.

    Carries the answer ``budget``, the ``created_at`` anchor, the STORED ``timeout_at`` (sync budget
    or async ``expiry_at``), and the monotonic ``deadline`` bounding the synchronous phase.
    """

    budget: float
    created_at: datetime
    timeout_at: datetime
    deadline: float


@dataclass(frozen=True)
class CallbackTicket:
    """A minted callback capability: the opaque ticket, its TTL, and the public callback URL.

    The URL is the one the human (or channel) acts on.
    """

    ticket: str
    ticket_ttl: int
    callback_url: str


def resolve_deadline(
    mode: str, timeout: float | None, expiry_at: datetime | None, settings: InteractionsSettings
) -> DeadlineWindow:
    """Compute the ask's budget, anchor, stored deadline and monotonic deadline.

    Produces ``budget``, ``created_at``, stored ``timeout_at`` and the monotonic ``deadline`` for
    the synchronous phase.

    A sync question's stored deadline is its answer budget; an async park's is its
    ``expiry_at`` (no caller blocks on it — the expiry reaper resumes work). ONE
    monotonic ``deadline`` bounds the synchronous phase (delivery attempts + backoff +
    the sync answer wait), so delivery time shrinks a sync caller's wait and a sync
    caller can never block past the budget.
    """
    budget = settings.answer_timeout_seconds if timeout is None else timeout
    if budget <= 0:
        # Redis BLPOP treats 0 as "block forever" — the opposite of no-wait — so a
        # non-positive budget can never mean anything sane here.
        raise ValueError(f"timeout must be positive, got {budget!r}")
    created_at = datetime.now(UTC)
    if mode == "async":
        if expiry_at is None:
            raise AssertionError
        timeout_at = expiry_at
    else:
        timeout_at = created_at + timedelta(seconds=budget)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    return DeadlineWindow(budget=budget, created_at=created_at, timeout_at=timeout_at, deadline=deadline)


def mint_callback_ticket(
    settings: InteractionsSettings, window: DeadlineWindow, mode: str, *, force: bool
) -> CallbackTicket | None:
    """Mint the callback ticket + URL when ``force``, else ``None``.

    ``force`` is set for an external format , answered at the public callback route, or a
    channel-delivered question, whose reply is claimed by the ticket. The ticket TTL is the seconds
    to the stored deadline (ceiled, floor 1s) plus — for an async park — the same retention horizon
    (``idle_ttl_seconds``) the park's state ``_key_ttl`` adds, so the callback door and the
    authenticated ``/answer`` door stay answerable through the identical park window.
    """
    if not force:
        return None
    # The settings validator guarantees a set TAI_PUBLIC_BASE_URL is https:// (or http://
    # on a loopback host); only absence is checked here.
    prefix = callback_url_prefix()
    if prefix is None:
        raise RuntimeError(
            f"external answer_format (and channel delivery) requires {PUBLIC_BASE_URL_SETTING} to be set"
        )
    ticket = secrets.token_urlsafe(32)
    ticket_ttl = max(1, math.ceil((window.timeout_at - window.created_at).total_seconds()))
    if mode == "async":
        ticket_ttl += settings.idle_ttl_seconds
    callback_url = f"{prefix}{ticket}"
    return CallbackTicket(ticket=ticket, ticket_ttl=ticket_ttl, callback_url=callback_url)
