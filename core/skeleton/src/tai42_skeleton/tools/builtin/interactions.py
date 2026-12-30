"""The builtin interactions tools: the ``ask`` shim, the answer door's tool face and the generic parked-run tools.

The parked-run tools are ``list_parked`` / ``resume_parked`` / ``cancel_parked``. ``interaction_answer`` is the
answer door's one operation called under the run's bound identity, its gates and texts the door's.

``ask`` lets an agent pause mid-run to ask a human a question — in ``mode="sync"`` it blocks
until the answer (or a timeout) returns; in ``mode="async"`` it PARKS, returning a
``SuspendedInteraction`` at once, and a later answer/expiry resumes the agent out of band. The
three generic tools are thin, LLM-facing shims over the platform's shared-visit facade, so a
run inspects, resumes/takes, or cancels the parked interactions on its own subject.
"""

from datetime import datetime
from typing import Any, Literal

from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerMismatchPolicy, AskAnswer, SuspendedInteraction
from tai42_contract.tools import TOOL_META_PAUSES

from tai42_skeleton.interactions import ask as _ask
from tai42_skeleton.operations.interactions import answer_interaction
from tai42_skeleton.tools.tool_errors import refusals_as_tool_errors

# A sync ask returns the ``AskAnswer`` JSON ``{answer, reply_to, params}``, the object a parked
# ask's driver hands back too, so the tool declares that object's schema. An async ask's park
# sentinel is admitted beside it by the MCP edge's park markers.
_ANSWER_SCHEMA: dict[str, Any] = AskAnswer.model_json_schema()


@tai42_app.tools.tool(output_schema=_ANSWER_SCHEMA, tags={"interactions"}, meta={TOOL_META_PAUSES: True})
async def ask(
    question: str,
    answer_format: str = "text",
    options: list[str] | None = None,
    schema: dict[str, Any] | None = None,
    group_id: str | None = None,
    timeout: float | None = None,
    link: str | None = None,
    channel: str | None = None,
    recipient: str | None = None,
    audience: str | None = None,
    media: list[dict[str, Any]] | None = None,
    mode: Literal["sync", "async"] = "sync",
    expiry_at: datetime | None = None,
    on_mismatch: Literal["retry", "bridge"] = "retry",
    data: dict[str, Any] | None = None,
    pages: list[dict[str, Any]] | None = None,
    to: Literal["user", "caller"] = "user",
    payload: dict[str, Any] | None = None,
    on_expiry: Literal["kill", "resume"] = "kill",
    reaction_tool: str | None = None,
    reactions: dict[str, Any] | None = None,
    wording: dict[str, Any] | None = None,
    time_zone: str | None = None,
) -> Any:
    """Ask a human a question mid-run.

    In "sync" mode block until they answer; in "async" mode park the caller and return a
    suspension sentinel immediately.

    Args:
        question: The question shown to the human.
        answer_format: How the answer (the result's ``answer``) is collected and typed:
            - "text": free-form text, returned as a string.
            - "confirm": a yes/no choice, returned as a bool.
            - "select": one value from ``options``, the chosen string returned.
            - "form": a structured object validated against ``schema``, returned
              as a dict.
            - "external": the human acts on an EXTERNAL surface (sign, approve,
              pay) reached through ``link``, and the external system delivers the
              answer through a public callback URL. Returns the callback payload.
            - "free": any JSON value, returned as given (checked against ``schema``
              when one is given).
        options: For "select", the allowed values (required) — the answer is one of
            them. For "text", an OPTIONAL list of suggested replies: a tap submits that
            option's text as the free-text answer (any string is still accepted), so it
            is a convenience, not a constraint. Forbidden for every other format.
        schema: A JSON schema describing the answer; required for "form", optional for
            "external" and "free" (the answer is checked against it). A "form"
            delivered over a ``channel`` must use the channel-deliverable subset: root object with a
            non-empty ``properties`` map, every property a scalar
            (string/boolean/integer/number), ``enum`` only on a string property
            (a non-empty list of strings), and ``required`` naming only declared
            properties. A richer schema is rejected before the question is stored.
        group_id: An optional thread key grouping related questions.
        timeout: Seconds to wait before raising; defaults to the configured
            interactions timeout.
        link: Required for "external", forbidden otherwise. A URL template
            containing the literal placeholder ``{callback_url}``, which is
            substituted with the public callback URL before the human visits it.
        channel: Optional name of a registered delivery channel that pushes the
            question to a human on an external medium (e.g. a chat or SMS
            channel) and bridges the reply back. Omit for the default inbox
            surface. Forbids ``link`` — the channel owns delivery. A ``form``
            question is delivered only over a channel that advertises form
            delivery; a channel without that capability refuses it loudly, and its
            ``schema`` must use the channel-deliverable subset (see ``schema``).
            An unknown name is rejected before the question is stored.
        recipient: Optional per-call address (chat id, phone number, ...) the
            named channel sends to; the channel validates it against its
            operator allowlist and refuses an unlisted address. Omit to use
            the channel's operator-configured default recipient. Requires
            ``channel`` — an address is meaningless without one.
        audience: The principal this question is addressed to. Left unset, a
            non-administrator's question is addressed to their own principal and
            an administrator's to the administrators. Distinct from
            ``recipient``, which is a channel delivery address, not a principal.
        media: Optional display-only images and links shown WITH the question in
            the Studio inbox; each item is an object
            ``{"kind": "image"|"link", "url": ..., "caption": ...?}``. For an
            ``image`` the url is an absolute ``https`` URL or a ``data:image/*``
            URI (remote images are https-only — the inbox CSP blocks ``http:``
            images); for a ``link`` it is an absolute ``http(s)`` URL. A
            ``data:image/*`` URI is stored by the platform and the record keeps a
            served reference to it, not the inline bytes. ``caption`` is the image
            alt text or link label. The item count is bounded by a loose platform
            guard, within a per-request total URI budget. Media is display-only —
            the human still answers via ``answer_format``. It renders in the Studio
            inbox AND, when a ``channel`` delivers the question, rides the delivery so
            the channel shows it alongside the question text; a channel that renders
            only text ignores it (media is an enhancement, never a refusal). Invalid
            media fails the call before the question is stored.
        mode: The wait discipline. "sync" (the default) blocks and returns the
            answer object (see Returns). "async" PARKS the caller: it stores (and optionally
            delivers) the question but returns a suspension sentinel immediately,
            and a later answer or expiry resumes the run's driver out of band.
            An "async" ask requires a resuming driver bound by the engine.
        expiry_at: The async park deadline — when the parked question expires.
            Only valid with mode="async" and mutually exclusive with ``timeout``.
        on_mismatch: What a channel-delivered ask does with a participant reply a
            LIVE ask REFUSES (its format did not fit):
            - "retry" (the default): keep the ask parked and tell the participant what
              is expected so they answer again in place.
            - "bridge": treat an unmatched reply as a DIGRESSION — keep the ask
              parked with NO participant notice and hand the reply to the conversation
              as a fresh routed turn, so the ask ends only by a real answer or its
              timeout, never by unmatched input.
            Takes effect only on a channel-delivered ask; an inbox-only ask ignores it.
        data: Per-send enrichment for a "form" ask (forbidden otherwise). An object
            ``{"values": {prop: value}, "options": {prop: [{"value", "label"?}]}}``:
            ``values`` prefills a property's control with a known value (validated
            against that property's schema); ``options`` supplies a per-send choice
            list for a string property, REPLACING its schema ``enum`` for this send
            only (labels shown, values submitted). Unknown property, a value that
            fails its schema, or options on a non-string property is rejected before
            the question is stored.
        pages: Per-send step layout for a "form" ask (forbidden otherwise). A list of
            ``{"title": ..., "elements": [...]}`` splitting the form into ordered steps.
            ``elements`` is the page's ordered list, drawn in that order: a field
            ``{"kind": "field", "name": prop}`` or a display block (``heading``/``body``/
            ``image``); every top-level property must appear as a field on exactly one
            page. Omit for a single-page form. The submitted answer is the union of all
            pages' fields.
        reaction_tool: The handler tool run whenever a declared reaction trigger fires on
            a "form" ask, under the park's rebound identity and state context (forbidden on
            every other format). Pairs with ``reactions`` — each requires the other — and a
            reacting form must use ``mode="async"``. A reacting form delivered over a
            ``channel`` requires that channel to advertise form reaction (refused loudly
            otherwise); a ``channel``-less reacting form is served by the in-app reaction
            door. Omit both ``reaction_tool`` and ``reactions`` for a static form.
        reactions: The reaction declaration for a "form" ask (forbidden otherwise). An
            object declaring the triggers — ``field_changed``, ``page_advanced``,
            ``submitted`` — that run ``reaction_tool`` while the form is open, and the
            ``choices`` fields a reaction may re-supply (any ``choices`` field requires the
            ``submitted`` trigger). ``deadline_seconds`` is the seconds one reaction may take
            (omitted, the deployment's own deadline). Pairs with ``reaction_tool`` — each requires the other.
        wording: The caller's per-send catalogue of the question's platform-drawn texts, in the
            end-user's language (absent, every surface shows its own word). An object grouped by
            what each word decorates — ``form`` (a form's chrome: title/open/cancel/back/submit,
            review line, the refusal summary line, the could-not-update sentence, the
            step-progress line, and per-field picker placeholders, yes/no words, length hint,
            required sentence and list words), ``choice`` (a choice list's control
            label, numbered-reply hint, group name), ``answer`` (a non-form question's open /
            affirmative / negative / submit controls, reply hint, and the ``rejected`` /
            ``rejected_final`` refusal sentences), ``lines`` (the delivery message's answer-link /
            deadline / reply / options lines), ``answer_page`` (the confirm/done/awaiting pages,
            the form page's submitted copy and its own validation/error sentences) and ``status``
            (in-flight and settled status copy). Each member is admitted only on a send that draws
            it; a member a format has no control for is refused loudly.
        time_zone: The IANA time zone of the people asked (``Europe/Paris``). A form's moving dates
            (``today+7``) are counted from its day (absent, from UTC's), and a date and time
            answered without an offset is read in it.
        to: Who the question is addressed to. "user" (the default) is a human answered
            through the inbox/callback/channel surfaces. "caller" addresses another RUN:
            the ask carries NO out-of-band delivery — it parks this run and its answer is
            handed back by the run that resolves it. A "caller" ask is always mode="async".
        payload: A structured value a "caller" ask hands the resolving run in place of (or
            beside) ``question``; when given, ``question`` may be empty. Forbidden for "user".
        on_expiry: What happens when a parked ask's deadline lapses unanswered. "kill" (the
            default) tears the whole run chain down; "resume" resumes with the expiry marker.
            Applies only to an async park.

    Returns:
        In "sync" mode the object ``{"answer", "reply_to", "params"}``: ``answer`` is the typed
        answer (text -> str, confirm -> bool, select -> chosen value, form -> validated dict,
        external -> the callback payload); ``reply_to`` is the message the answering reply quoted
        (``{"message_id", "status", "text"}``), or null when it quoted none or the answer did not
        come over a channel; ``params`` is the channel's extra detail of the answering tap or
        reply, or null. In "async" mode the park sentinel; the run's driver later hands the same
        object back as the ask's result.

    Raises:
        InteractionTimeoutError: No answer arrived before the timeout elapsed.
        InteractionCancelledError: The question was cancelled while the call waited.
        InteractionLimitError: Too many questions are already open (the
            ``max_concurrent`` guard tripped).
        ValueError: The ``answer_format``, its argument combination, the
            ``channel`` combination, or the ``audience`` (blank, or naming no
            principal: ``audience <id> names no principal``) is invalid.
        AudienceOutsidePersonError: A non-administrator addressed a principal
            outside their own person.
        RuntimeError: An ``external`` question (or one bound to a ``channel``)
            was asked without ``TAI_PUBLIC_BASE_URL`` configured.
    """
    result = await _ask(
        question,
        answer_format=answer_format,
        options=options,
        schema=schema,
        data=data,
        pages=pages,
        reaction_tool=reaction_tool,
        reactions=reactions,
        wording=wording,
        time_zone=time_zone,
        group_id=group_id,
        timeout=timeout,
        link=link,
        channel=channel,
        recipient=recipient,
        on_mismatch=AnswerMismatchPolicy(on_mismatch),
        audience=audience,
        # A ``list[dict]`` is a valid ``list[MediaItem | dict]`` argument; the
        # invariant-list check is a type-system limitation, not a runtime one.
        media=media,  # type: ignore[arg-type]
        mode=mode,
        expiry_at=expiry_at,
        to=to,
        payload=payload,
        on_expiry=on_expiry,
    )
    if isinstance(result, SuspendedInteraction):
        return result
    return result.model_dump(mode="json")


@tai42_app.tools.tool(tags={"interactions"}, tier="write")
async def interaction_answer(interaction_id: str, answer: Any) -> dict[str, Any]:
    """Answer a pending question addressed to you, as its card or its answer route answers it.

    The answer is the value as given: a ``free`` question's answer is the structured value itself. A question the
    person completes at a link is not answered here. A refusal leaves the question as it was.

    Args:
        interaction_id: The question to answer (a session read's ``ask``, or a pending question's id).
        answer: The answer, in the question's format.

    Returns:
        ``{interaction_id, status}``, the answer door's answer.
    """
    with refusals_as_tool_errors():
        return await answer_interaction(interaction_id, answer)


@tai42_app.tools.tool(tags={"interactions"})
async def list_parked() -> list[dict[str, Any]]:
    """List the interactions parked on the current run's subject.

    Returns every parked interaction addressed to this run — pending asks (``asking``), asks being
    resumed (``running``), and resolved runs' waiting outcomes (``finished``/``failed``). Each entry
    has its ``id`` and ``status``; an ``asking`` one also has its addressing (``to``, ``asked_by``),
    ``question`` and answer-format fields, a ``finished`` one its ``result``, a ``failed`` one its
    ``error``; a ``running`` one may have its ``id`` and ``status`` alone. Use it to see what is
    waiting before resuming, taking, or cancelling one with the tools below.

    Returns:
        A list of parked-interaction entry objects (empty when nothing is parked).
    """
    entries = await tai42_app.interactions.list_parked()
    return [entry.model_dump(mode="json") for entry in entries]


@tai42_app.tools.tool(tags={"interactions"})
async def resume_parked(interaction_id: str, payload: Any = None) -> dict[str, Any]:
    """Resume a parked caller ask with an answer, or TAKE a resolved run's waiting outcome.

    With ``payload`` given, resume the ``asking`` caller ask ``interaction_id`` with that answer and
    return the resumed run's next outcome. With ``payload`` omitted (or null), TAKE the waiting
    outcome of a ``finished`` interaction (its result is returned) — a ``failed`` one raises so the
    caller fails as the resolved run did.

    Args:
        interaction_id: The parked interaction to resume or take (from ``list_parked``).
        payload: The answer to resume the caller ask with; omit (or pass null) to take a waiting
            outcome instead of resuming.

    Returns:
        The visit outcome: the action taken, and the resumed run's result, new caller asks, or
        re-park.
    """
    if payload is None:
        outcome = await tai42_app.interactions.resume_parked(interaction_id)
    else:
        outcome = await tai42_app.interactions.resume_parked(interaction_id, payload)
    return outcome.model_dump(mode="json")


@tai42_app.tools.tool(tags={"interactions"})
async def cancel_parked(ids: list[str]) -> dict[str, Any]:
    """Cancel the parked interactions named in ``ids`` on the current run's subject, taking each one's run down.

    Each named interaction's whole run is taken down for good — every open ask of the run, nested
    runs and the callers waiting on it; nothing of the run is resumed; the channel that delivered
    an ask releases what it held for it, so the person's address is free for the
    next ask at once, and nothing is said to the person. Use it to withdraw asks a run no longer
    needs answered.

    Args:
        ids: The parked interaction ids to cancel (from ``list_parked``).

    Returns:
        The visit outcome naming the ids cancelled.
    """
    outcome = await tai42_app.interactions.cancel_parked(ids)
    return outcome.model_dump(mode="json")
