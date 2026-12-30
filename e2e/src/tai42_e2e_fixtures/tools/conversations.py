"""Conversation probes, each run in this process: the delivery sweep, a stub channel's inbound message
and inbound answer, and a run that states its conversation's language.

The stalled-delivery sweep is a periodic in-process recovery loop with no HTTP or CLI
door, so a test cannot drive one pass on demand from outside the SUT. This probe runs
``sweep_stalled_deliveries`` through the skeleton's own seam inside the live worker: the
same pass the periodic loop runs, against the same conversations store the worker serves,
so a corrupt ``pending_delivery``/``provisional`` row a test seeded is moved to the
terminal ``failed`` state exactly as a scheduled sweep would move it.

Probes never mock — the effect is the SUT's own store transition."""

from __future__ import annotations

import os
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText

from tai42_e2e_fixtures.tools.ask_results import answered


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_sweep_stalled_deliveries() -> dict:
    """Run ONE stalled-delivery sweep pass in THIS process and report it ran.

    Drives the skeleton's ``sweep_stalled_deliveries`` against the conversations store
    this worker is wired to, so a test can observe the sweep's transitions (an
    unrecoverable row moved to terminal ``failed``) without waiting for the periodic
    loop's interval."""
    from tai42_skeleton.conversations.delivery import sweep_stalled_deliveries

    await sweep_stalled_deliveries()
    return {"swept": True, "pid": os.getpid()}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_channel_inbound(
    channel: str,
    our_identity: str,
    client_address: str,
    text: str,
    provider_message_id: str,
    medium_message_id: str | None = None,
    reply_to_medium_message_id: str | None = None,
) -> dict:
    """Accept one inbound message on ``channel`` IN THIS process and report its record id.

    A stub channel registers no inbound HTTP door, so a test cannot POST a webhook to it;
    this probe drives the same ``tai42_app.conversations.accept`` seam a real channel
    adapter calls, scheduling a bridged turn on the ``(channel, our_identity)`` route. The
    accountable per-address cap key is the ``client_address`` (a stub channel's attested
    address). ``medium_message_id`` is the id the medium gave this message, or ``None`` when it gave
    none; ``reply_to_medium_message_id`` is the medium id of the message this one quotes, or
    ``None`` when it quotes none. The turn runs in the background; the accepted ``message_id`` is
    returned at once."""
    message_id = await tai42_app.conversations.accept(
        channel=channel,
        our_identity=our_identity,
        client_address=client_address,
        cap_key=client_address,
        text=text,
        provider_message_id=provider_message_id,
        medium_message_id=medium_message_id,
        reply_to_medium_message_id=reply_to_medium_message_id,
    )
    return {"message_id": message_id, "pid": os.getpid()}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_channel_inbound_answer(
    channel: str,
    our_identity: str,
    client_address: str,
    text: str,
    provider_message_id: str,
    interaction_id: str,
    medium_message_id: str | None = None,
) -> dict:
    """Hand one inbound reply to the ask ``interaction_id`` on a stub channel IN THIS process.

    A stub channel registers no inbound HTTP door; this probe drives the same
    ``tai42_app.channels.handle_inbound_answer`` ladder a real channel's door calls, with the stub's
    correlation store, on the key the stub reserved when it delivered the ask (its interaction id).
    ``medium_message_id`` is the id the medium gave the reply, or ``None`` when it gave none.
    Returns the ladder's outcome."""
    from tai42_contract.channels import InboundBridge

    from tai42_e2e_fixtures.stub_correlation import stub_correlation_store

    result = await tai42_app.channels.handle_inbound_answer(
        channel_id=channel,
        correlation_key=interaction_id,
        answer=text,
        store=stub_correlation_store,
        bridge=InboundBridge(
            channel_id=channel,
            our_identity=our_identity,
            client_address=client_address,
            cap_key=client_address,
            provider_message_id=provider_message_id,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=None,
            bridge_text=text,
        ),
    )
    return {"outcome": result.outcome.value, "pid": os.getpid()}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_sensitive_ask(
    question: str,
    channel: str | None = None,
    recipient: str | None = None,
    answer_format: str = "text",
    schema: dict[str, Any] | None = None,
) -> object:
    """Ask ``question`` over ``channel`` (to ``recipient``, else the channel's default) as a
    SENSITIVE question and return the answer. A session names no ``channel``: its ask goes where
    its turn came from.

    The ``ask`` tool carries no ``sensitive`` argument, so a test cannot raise a sensitive
    question through it; this probe calls the same ``tai42_app.interactions.ask`` helper with
    ``sensitive=True``, blocking until the participant answers, so a test can observe what the
    platform keeps of a sensitive reply. It returns the answer, never the whole answer object: a
    sensitive answer object refuses to encode."""
    return answered(
        await tai42_app.interactions.ask(
            question,
            answer_format=answer_format,
            schema=schema,
            channel=channel,
            recipient=recipient,
            sensitive=True,
        )
    ).answer


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_state_language(
    locale: str, reply: str | None = None, channel: str | None = None, recipient: str | None = None
) -> str:
    """State ``locale`` as the conversation's language, then answer ``reply``, or raise when it is ``None``.

    With ``channel`` and ``recipient`` the conversation is the one of that address, and ``reply`` is also sent
    there by ``notify_user``, as a run no conversation started speaks."""
    address = {} if channel is None else {"channel": channel, "recipient": recipient}
    await tai42_app.tools.run_tool("state_conversation_language", {"locale": locale, **address})
    if reply is None:
        raise RuntimeError(f"no answer after stating {locale!r}")
    if address:
        await tai42_app.tools.run_tool("notify_user", {"message": reply, **address})
    return reply


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_localized_text(template_id: str, locale: str) -> str:
    """Answer the stored text ``template_id`` in the languages the turn started with, and state ``locale``."""
    context = tai42_app.states.context()
    candidates = context.candidates if context is not None else None
    locales = candidates.locales if candidates is not None else ()
    await tai42_app.tools.run_tool("state_conversation_language", {"locale": locale})
    return await tai42_app.storage.resource_manager.render_templated_text(TemplatedText(id=template_id), locales)
