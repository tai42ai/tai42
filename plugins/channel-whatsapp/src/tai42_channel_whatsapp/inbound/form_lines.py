"""The texts a step of an endpoint-driven WhatsApp form is answered with.

A field's own ``invalid`` and ``required`` sentences are the sender's: an ask keeps them in its sidecar, an ask-less
form carries them as screen ``data``, which the request holds. Every other text is a reply of the conversation the
form's token names.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from tai42_contract.conversations import ResolvedReplyTexts

from tai42_channel_whatsapp.conversation_texts import conversation_texts
from tai42_channel_whatsapp.endpoint_form_sidecar import EndpointForm
from tai42_channel_whatsapp.flow_token import FlowToken


async def form_texts(token: FlowToken | None) -> ResolvedReplyTexts:
    """The replies of the conversation ``token`` names; the built-in ones where the request held no token of ours."""
    if token is None:
        return await conversation_texts(None, None)
    return await conversation_texts(token.phone_number_id, token.wa_id)


def refused_line(texts: ResolvedReplyTexts, items: Iterable[tuple[str, str]]) -> str:
    """A refusal's pop-up summary, its ``{fields}`` the ``Label: sentence`` of each failing field in ``items``."""
    return texts.text("form_refused", fields="; ".join(f"{label}: {sentence}" for label, sentence in items))


def caller_sentence(
    form: EndpointForm, data: dict[str, Any], names: dict[str, str], name: str, member: str
) -> str | None:
    """The caller's ``invalid`` or ``required`` sentence (``member``) for a field; ``None`` when the caller set none.

    It is an ask's sidecar's, else the ``__invalid`` / ``__required`` carrier an ask-less form's request forwarded.
    """
    own = (form.required if member == "required" else form.invalid).get(name)
    if own:
        return own
    carried = data.get(f"{names[name]}__{member}")
    return carried if isinstance(carried, str) and carried else None
