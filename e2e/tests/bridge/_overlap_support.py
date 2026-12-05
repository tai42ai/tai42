"""Shared helpers for the overlap bridge suite.

The overlap specs drive the ``e2e_overlap_probe`` / ``e2e_overlap_yield`` tool targets over the
web channel (its own public routes are the medium, and each opened page mints a fresh visitor so
no per-address cap is shared between specs) and read back the per-turn payloads the probe RPUSHes.
These helpers build the tool ``start_expr`` that maps the turn's overlap keys onto the probe
kwargs, send a message, match a reply frame, and read a recorded model request — the shape every
overlap spec shares.

Named ``_overlap_support`` (leading underscore) so pytest never collects it as a test module.
"""

from __future__ import annotations

from collections.abc import Callable

from tai42_e2e.webchat import WebChatClient


def probe_start_expr(marker: str, *, hold_seconds: float = 0.0) -> str:
    """The ``start_expr`` mapping a turn's overlap keys onto ``e2e_overlap_probe`` kwargs.

    ``message`` is the turn's whole text, ``messages`` / ``superseded`` the ``deliver="all"``
    batch and dropped records (``null`` under ``deliver="one"``), ``key`` the fixed probe marker
    the spec reads back under, and ``hold_seconds`` the hold that keeps the turn open."""
    return (
        f'{{key: "{marker}", message: .message, messages: .messages, '
        f"superseded: .superseded, hold_seconds: {hold_seconds}}}"
    )


def yield_start_expr(marker: str, *, wait_seconds: float = 8.0) -> str:
    """The ``start_expr`` mapping a turn's overlap keys onto ``e2e_overlap_yield`` kwargs."""
    return (
        f'{{key: "{marker}", message: .message, messages: .messages, '
        f"superseded: .superseded, wait_seconds: {wait_seconds}}}"
    )


async def send_web(web: WebChatClient, text: str) -> str:
    """Send one visitor message and return the accepted record's ``message_id``.

    The web door acks on accept (the turn runs in the background), so the id is returned before
    the turn completes — a spec posts the next overlapping message while this turn is still held."""
    sent = await web.send(text)
    assert sent.status_code == 200, sent.text
    return sent.json()["data"]["message_id"]


def reply_matching(text: str) -> Callable[[str, dict], bool]:
    """A predicate for an outbound reply frame whose text carries ``text``."""
    return lambda event, data: event == "chat.message" and data.get("direction") == "out" and text in data["text"]


def entry_texts(entry: dict, field: str) -> list[str]:
    """The ordered ``text`` values of a probe entry's ``messages`` / ``superseded`` list.

    ``e2e_overlap_probe`` records the raw payload entries, each an ``{id, text, accepted_at}``
    object; a spec asserts on the ordered texts. A ``null`` field (``deliver="one"``) reads as an
    empty list."""
    values = entry.get(field)
    if values is None:
        return []
    return [item["text"] for item in values]


def joined(*texts: str) -> str:
    """The whole-turn text the platform joins a batch into: the parts in order, blank-line joined."""
    return "\n\n".join(text for text in texts if text.strip())


def request_content_mentions(llm_request: dict, needle: str) -> bool:
    """Whether any message content in a recorded model request contains ``needle`` as a real string, so a joined text
    with its literal blank-line joins is matched, not its escaped JSON form."""
    contents = [m.get("content") for m in llm_request.get("messages", []) if isinstance(m.get("content"), str)]
    return any(needle in content for content in contents)
