"""The ``ask`` author surface — a typed-callable Protocol.

``Ask`` is the engine-agnostic human-in-the-loop entry point: an awaitable
called with a ``question`` (and an optional answer shape). In ``mode="sync"`` it
blocks until a human answers and returns an :class:`AskAnswer` (the typed answer,
the message the answering reply quoted, and the channel's params); in ``mode="async"``
it PARKS the caller and returns a sentinel, and a later answer/expiry resumes
work out of band. An implementation persists the question, blocks on (or parks
against) a reply channel, and raises on timeout — but the contract fixes only
the call shape, not how the wait is realized. ``timeout`` (sync) and
``expiry_at`` (async) are two ways to bound the wait and are mutually
exclusive; ``check_ask_timing`` enforces that, since a Protocol cannot.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from tai42_contract.interactions.models import AnswerMismatchPolicy

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime

    from pydantic import BaseModel

    from tai42_contract.hooks.models import TopicVerifierBinding
    from tai42_contract.interactions.models import (
        AskAnswer,
        FormData,
        FormPage,
        FormReactions,
        MediaItem,
        SuspendedInteraction,
        Wording,
    )


def check_ask_timing(*, timeout: float | None, expiry_at: datetime | None) -> None:
    """Reject a ``timeout``+``expiry_at`` combination the ask cannot honor.

    A sync ``timeout`` and an async ``expiry_at`` bound the same wait two ways;
    setting both is a caller error a Protocol cannot catch at runtime.
    """
    if timeout is not None and expiry_at is not None:
        raise ValueError("timeout and expiry_at are mutually exclusive")


@runtime_checkable
class Ask(Protocol):
    """The interaction-ask facet: pose a question to a human and receive the typed answer."""

    async def __call__(
        self,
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
        """Ask a human ``question`` and return the answer as an :class:`AskAnswer`.

        In ``mode="sync"`` block until the answer returns; in ``mode="async"`` park the caller
        and return a ``SuspendedInteraction`` immediately.

        A sync ask returns an :class:`AskAnswer`. Its ``answer`` is the typed answer per
        ``answer_format`` (text->str, confirm->bool, select->chosen value, form->validated
        dict); its ``reply_to`` is the message the answering reply quoted
        (:class:`~tai42_contract.conversations.ReplyTo`), ``None`` when it quoted none or the
        answer did not come over a channel; its ``params`` is the channel's opaque enrichment of
        the answering tap or reply, ``None`` when there is none. Implementations raise a
        timeout error when the budget elapses with no answer, and ``ValueError``
        for a bad format/argument combination.

        ``link`` is required when ``answer_format="external"`` and forbidden
        otherwise. A ``str`` link is a template containing the literal placeholder
        ``{callback_url}``; a callable receives the callback URL and returns the
        final external URL (creating the external resource is the callable's job).
        The returned ``answer`` for external is the payload delivered by the callback
        (a dict from the POST body, or a dict of query params via the GET confirm
        flow), validated against ``schema`` when one was declared.

        ``data`` and ``pages`` enrich a ``form`` ask for ONE send (forbidden on
        every other format). ``data`` (a :class:`FormData` or its dict) prefills
        ``values`` into the form's controls and supplies per-send ``options`` — a
        choice list that REPLACES a property's schema ``enum`` for this send only,
        so a variant needs no re-published form. ``pages`` (a list of
        :class:`FormPage` or their dicts) splits the form into ordered steps, each
        naming the top-level properties it collects; every property appears exactly
        once and absent ``pages`` means one page. Both are validated against the
        form's schema before any state is written; the answer is the union of all
        fields regardless of paging.

        ``reaction_tool`` and ``reactions`` make a ``form`` ask REACT while it is
        open (forbidden on every other format). ``reaction_tool`` names a registered
        tool run — under the park's rebound identity and state context — whenever a
        declared trigger fires; ``reactions`` (a :class:`FormReactions` or its dict)
        declares those triggers (``field_changed``, ``page_advanced``, ``submitted``),
        the ``choices`` fields a reaction may re-supply and the ``deadline_seconds`` one
        reaction may take (absent, the installation's). Each requires the other, a
        reacting form must be ``mode="async"``, and any ``choices`` field requires the
        ``submitted`` trigger. A reacting form over a ``channel`` needs that channel to
        advertise ``supports_form_reaction``; a ``channel=None`` reacting form is served
        by the in-app reaction door. Absent both is a static form.

        ``verifier`` (a :class:`~tai42_contract.hooks.TopicVerifierBinding`,
        ``{"verifier", "config"}``) binds a registered webhook verifier
        to the external callback so the signed server-to-server answer is
        authenticated before it is recorded; it is only valid with
        ``answer_format="external"`` and forbidden otherwise.

        ``channel`` names a registered channel (resolved via
        ``tai42_app.channels``) that delivers the question to a human on an
        out-of-band medium instead of only the Studio inbox; ``None`` keeps the
        inbox-only default. Valid with any ``answer_format`` — when set, the
        implementation mints a callback ticket so the channel can bridge the
        human's reply back — but forbidden together with ``link`` (a channel
        owns its own delivery). ``recipient`` is an OPTIONAL per-call address
        the named channel validates against its operator allowlist — an
        unlisted address makes the ask fail; omitted, the channel sends to
        its operator-configured default recipient. ``recipient`` is forbidden
        when ``channel`` is ``None`` (an address is meaningless without a
        channel to send on).

        ``on_mismatch`` is the digression policy for a participant reply a LIVE
        channel-delivered ask REFUSES (the reply did not fit the question's
        format). ``AnswerMismatchPolicy.RETRY`` (the default,
        today's behavior) keeps the ask parked and tells the participant what is
        expected so they answer again in place; ``AnswerMismatchPolicy.BRIDGE``
        treats an unmatched reply as a DIGRESSION — it keeps the ask parked with
        NO participant notice and hands the reply to the conversation as a fresh routed
        turn, so the ask ends only by a real answer or its timeout, never by
        unmatched input. It takes effect only on a channel-delivered ask (the
        shared inbound-answer ladder reads it); an inbox-only ask records it but
        never reaches the ladder.

        ``wording`` is the OPTIONAL per-send catalogue of the question's
        platform-drawn texts — buttons, headings, input hints, message lines,
        answer-page sentences, the refusal sentence the participant reads, status
        copy — grouped by what each decorates (a :class:`Wording` or its dict,
        coerced through the model). Each member is admitted only on a send that
        draws it (a member a format has no control for is refused), and the refusal
        sentence ``wording.answer.rejected`` fills an OPTIONAL ``{reason}`` token
        with the door's reason by a plain substitution. ``None`` (the default) draws
        every surface's own word.

        ``time_zone`` is the IANA time zone of the people asked (``Europe/Paris``), read
        where a surface knows no better: a form's moving dates (``today+7``) are counted
        from its day, and a date and time answered without an offset is read in it.
        ``None`` (the default) counts the days in UTC.

        ``sensitive`` marks the answer body as not-to-be-persisted AND wraps the
        returned ``answer`` in a ``SecretValue``: the caller reaches the real answer
        only through ``reveal()`` (its repr and JSON dump refuse to expose it),
        while the durable answered record keeps only the status. Use it for
        credentials or personal data.

        ``audience`` is the principal the question is addressed to; the write
        clamp decides it by the asker's role (unset: a non-administrator's ask
        addresses their own principal, an administrator's none). It is the
        isolation axis — a WHO — distinct from ``recipient`` (a channel delivery
        address, a WHERE); both may be set together.

        ``media`` is OPTIONAL display-only context rendered WITH the question in
        the inbox: images and links the human sees when reading the question.
        Each item is ``{kind: "image"|"link", url, caption?}`` — pass a
        ``MediaItem`` or a plain dict (coerced through ``MediaItem`` at request
        construction). A ``link`` url must be an absolute ``http(s)`` URL; an
        ``image`` url must be an absolute ``https`` URL or a ``data:image/*`` URI
        (remote images are https-only — the inbox CSP blocks ``http:`` images). A
        ``data:image/*`` URI is stored by the platform and the durable record keeps
        a served reference to it, not the inline bytes. Every url is a single line —
        whitespace and control/format characters are rejected.
        Caps on the REQUEST (each exceeded value raises, never truncates):
        ``MEDIA_MAX_ITEMS`` is a loose platform abuse guard on the item count (each
        channel refuses anything beyond its own native envelope), each url
        ``<= MEDIA_URL_MAX_CHARS`` (a data: URI ``<= MEDIA_DATA_URI_MAX_CHARS``),
        each caption ``<= MEDIA_CAPTION_MAX_CHARS``, and the summed url text across
        the list ``<= MEDIA_TOTAL_URI_CHARS``. Media never affects the human's
        ANSWER. It renders in the Studio inbox AND, on a channel-delivered ask, rides
        the ``ChannelDelivery.media`` forwarded to the channel plugin (a channel that
        renders media shows it with the question; one that renders only text ignores
        it). A ``data:image/*`` served reference is ABSOLUTE on the channel path (a
        vendor fetches it off-origin), so a channel ask carrying ``data:`` media
        requires ``TAI_PUBLIC_BASE_URL``. ``None`` (the default) attaches no
        media; a present list must be non-empty.

        ``mode`` selects the wait discipline: ``"sync"`` (the default) blocks and
        returns the :class:`AskAnswer`; ``"async"`` PARKS the caller, returning a
        ``SuspendedInteraction`` sentinel, and the answer/expiry resumes work out
        of band. ``expiry_at`` is the async deadline — the moment a parked question
        expires; async REQUIRES it (a park always carries a deadline) and it is
        mutually exclusive with ``timeout`` (``check_ask_timing`` enforces the
        exclusivity). ``None`` is valid only for a sync ask.

        ``to`` addresses the ask. ``"user"`` (the default) is a human answered
        through the inbox/callback/channel surfaces. ``"caller"`` addresses another
        RUN: the ask carries NO out-of-band delivery — it parks the asking run and
        its answer is handed back by the run that resolves it. A ``"caller"`` ask is
        always ``mode="async"`` and requires an ambient state context. ``payload`` is
        a structured value a ``"caller"`` ask hands the resolving run in place of (or
        beside) ``question`` (when given, ``question`` may be empty); it is forbidden
        on a ``"user"`` ask. ``on_expiry`` selects what the expiry reaper does when a
        parked ask's deadline lapses: ``"kill"`` (the default) tears the whole run
        chain down, ``"resume"`` resumes the continuation with the expiry marker.
        """
        ...


__all__ = ["Ask", "check_ask_timing"]
