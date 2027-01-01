"""The one table of a channel's rich-send capabilities and the fields each one gates.

A channel advertises each capability as an OPTIONAL class flag (absent = ``False``), so a
text-only channel is a valid target that declares none. ``notify_user`` refuses a gated field a
channel does not advertise, and the conversation delivery executor refuses an answer part that
needs one; both read this table. ``header``/``footer`` ride an already-gated choice surface and
``data``/``pages`` ride the form, so none of them carries a gate of its own.

:func:`message_reactor` is the gate of a message reaction, which is no part of a send.

:func:`check_channel_part` is the per-part check that follows the capability gate: the channel's
own template and form checks, run by ``notify_user`` and by the conversation send admission.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Any, Final

from tai42_contract.channels import Channel, ChannelTemplate, MessageReaction

from tai42_skeleton.interactions.form_schema import check_channel_form

# (field, Channel flag, part label, notification word). A sectioned list IS an interactive
# choice surface, so it rides the same flag as flat options.
RICH_CAPABILITIES: Final[tuple[tuple[str, str, str, str], ...]] = (
    ("media", "supports_media_notifications", "media", "media"),
    ("location", "supports_location_notifications", "location", "location"),
    ("template", "supports_template_notifications", "template", "template"),
    ("options", "supports_interactive_notifications", "interactive options", "interactive"),
    ("sections", "supports_interactive_notifications", "interactive sections", "interactive"),
    ("schema", "supports_form_notifications", "form", "form"),
)


def unsupported_capability(channel: Channel, values: Mapping[str, Any]) -> tuple[str, str] | None:
    """The first ``(part label, notification word)`` whose field is set in ``values`` and whose flag ``channel`` lacks.

    ``None`` when every set field is advertised. The flags are read defensively (``getattr`` with a
    ``False`` default), so a channel that never declares one is refused, never broken.
    """
    for field, flag, label, word in RICH_CAPABILITIES:
        if values.get(field) is not None and not getattr(channel, flag, False):
            return label, word
    return None


def message_reactor(channel_obj: Any, channel: str) -> Callable[[MessageReaction], Awaitable[None]]:
    """The method the channel ``channel_obj``, registered as ``channel``, puts a message reaction with.

    Raises ``NotImplementedError`` naming the channel where it does not advertise ``supports_message_reactions``.
    """
    if not getattr(channel_obj, "supports_message_reactions", False):
        raise NotImplementedError(f"channel {channel!r} does not support message reactions")
    return channel_obj.react_to_message


def check_channel_part(
    channel_obj: Channel,
    *,
    message: str,
    template: ChannelTemplate | None,
    schema: dict[str, Any] | None,
    option_fields: Collection[str],
    time_zone: str | None = None,
) -> None:
    """Refuse a part the channel ``channel_obj`` cannot draw, before any of it is sent.

    For a ``template``, the channel's OPTIONAL ``validate_template(template)`` hook, which parses
    the opaque parameters against the channel's own template-parameter schema; a channel without
    the hook passes every template here (its ``notify`` still refuses an unmappable one). For a
    ``schema``, :func:`~tai42_skeleton.interactions.form_schema.check_channel_form` with
    ``message`` as the question, the exact message the form is drawn with, the ``option_fields``
    whose choice list comes with the send, and the ``time_zone`` its dates and times are read in. Whatever
    is set is checked. Raises the hook's or the walk's ``ValueError`` unchanged.
    """
    if template is not None:
        validate_template = getattr(channel_obj, "validate_template", None)
        if validate_template is not None:
            validate_template(template)
    if schema is not None:
        check_channel_form(channel_obj, schema, message, option_fields, time_zone)
