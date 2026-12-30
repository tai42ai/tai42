"""The channel's form check: a schema is judged as the send that carries its option lists draws it."""

from __future__ import annotations

import pytest

from tai42_channel_whatsapp.channel import WhatsAppChannel

pytestmark = pytest.mark.usefixtures("whatsapp_env")

# A several-choice field whose list no schema names: it comes with the send.
_LIST_AT_THE_SEND = {
    "type": "object",
    "properties": {"topics": {"type": "array", "items": {"type": "string"}}},
    "required": ["topics"],
}


def test_a_field_whose_list_comes_with_the_send_passes():
    WhatsAppChannel().validate_form_schema(_LIST_AT_THE_SEND, "Which topics?", ("topics",))


def test_a_field_with_no_list_anywhere_is_refused():
    with pytest.raises(ValueError, match="'topics'"):
        WhatsAppChannel().validate_form_schema(_LIST_AT_THE_SEND, "Which topics?", ())
