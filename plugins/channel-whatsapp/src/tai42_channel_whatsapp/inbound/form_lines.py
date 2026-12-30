"""The caller's own words a step of an endpoint-driven WhatsApp form is answered with.

An ask keeps them in its sidecar; an ask-less form carries them as screen ``data``, which the request holds.
"""

from __future__ import annotations

from typing import Any

from tai42_channel_whatsapp.endpoint_form_sidecar import EndpointForm
from tai42_channel_whatsapp.flows_endpoint import form_line_carrier


def _own_or_carried(own: str | None, data: dict[str, Any], carrier: str) -> str | None:
    """An ask's ``own`` line, else the one an ask-less form's request carries under ``carrier``, if any."""
    if own:
        return own
    carried = data.get(carrier)
    return carried if isinstance(carried, str) and carried else None


def form_line(form: EndpointForm, data: dict[str, Any], member: str) -> str | None:
    """The caller's form-level ``member`` line: an ask's sidecar, else the carrier an ask-less form forwarded.

    ``None`` when the caller set none (an ask-less form carries the empty string for an unset line).
    """
    return _own_or_carried(form.lines.get(member), data, form_line_carrier(member))


def error_line(form: EndpointForm, data: dict[str, Any], items: list[tuple[str, str]]) -> str:
    """A refusal's pop-up summary: the caller's ``error_line``, else ``Label: sentence`` per failing field."""
    line = form_line(form, data, "error_line")
    if line is not None:
        return line
    return "; ".join(f"{label}: {text}" for label, text in items)


def caller_sentence(
    form: EndpointForm, data: dict[str, Any], names: dict[str, str], name: str, member: str
) -> str | None:
    """The caller's ``invalid`` or ``required`` sentence (``member``) for a field; ``None`` when the caller set none.

    It is an ask's sidecar's, else the ``__invalid`` / ``__required`` carrier an ask-less form's request forwarded.
    """
    own = (form.required if member == "required" else form.invalid).get(name)
    return _own_or_carried(own, data, f"{names[name]}__{member}")
