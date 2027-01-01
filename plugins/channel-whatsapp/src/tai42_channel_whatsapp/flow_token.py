"""The token a form this channel sends carries: which conversation and which form a request or a reply belongs to.

Meta hands the token back with every request of an open form and with the completed one, at any age, and nothing else
that names the conversation. So it holds the sending number and the person's address beside the form's own key: the
question's id for an ask, the schema's hash for an ask-less form.

The token names a person: no log line and no turn carries it. Both name the form by :attr:`AskFormToken.name` or
:attr:`NoticeFormToken.name`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from uuid import uuid4

_ASK_KIND: Final = "tai42-f"
_NOTICE_KIND: Final = "tai42-nf"


@dataclass(frozen=True)
class AskFormToken:
    """The token of a question's form."""

    phone_number_id: str
    wa_id: str
    interaction_id: str

    @property
    def wire(self) -> str:
        """The token as the form carries it."""
        return ":".join((_ASK_KIND, self.phone_number_id, self.wa_id, self.interaction_id))

    @property
    def name(self) -> str:
        """The question's id."""
        return self.interaction_id


@dataclass(frozen=True)
class NoticeFormToken:
    """The token of an ask-less form: its schema's hash, a random part, and the caller's tag where one is set."""

    phone_number_id: str
    wa_id: str
    schema_hash: str
    nonce: str
    form_tag: str | None

    @classmethod
    def new(cls, phone_number_id: str, wa_id: str, schema_hash: str, form_tag: str | None) -> NoticeFormToken:
        """The token of one more send of the form ``schema_hash`` names."""
        return cls(phone_number_id, wa_id, schema_hash, uuid4().hex, form_tag)

    @property
    def wire(self) -> str:
        """The token as the form carries it."""
        tag = () if self.form_tag is None else (self.form_tag,)
        return ":".join((_NOTICE_KIND, self.phone_number_id, self.wa_id, self.schema_hash, self.nonce, *tag))

    @property
    def name(self) -> str:
        """The schema's hash."""
        return self.schema_hash


FlowToken = AskFormToken | NoticeFormToken


def read_flow_token(raw: object) -> FlowToken | None:
    """The token ``raw`` spells, or ``None`` where it is none this channel makes."""
    if not isinstance(raw, str):
        return None
    kind, _, rest = raw.partition(":")
    if kind == _ASK_KIND:
        # The question's id is an opaque text of the asker's, so it takes the rest whole.
        parts = rest.split(":", 2)
        return AskFormToken(*parts) if len(parts) == 3 and all(parts) else None
    if kind == _NOTICE_KIND:
        parts = rest.split(":")
        if len(parts) in (4, 5) and all(parts):
            phone_number_id, wa_id, schema_hash, nonce, *tag = parts
            return NoticeFormToken(phone_number_id, wa_id, schema_hash, nonce, tag[0] if tag else None)
    return None
