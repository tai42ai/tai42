"""The program that moves a state's stored documents from one effective schema to the next."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class StateMigration(BaseModel):
    """How the stored documents move when a door changes a state's effective schema.

    ``program`` is a jq program evaluated once per stored document, and it emits exactly one value.

    - On a re-declare, an attach and a detach, ``.`` is the whole document in the current shape and
      the result is the whole document in the new one.
    - On a template replace, ``.`` is the subtree at the attach path, read as ``{}`` when the document
      holds no object there, and the result is the new subtree. ``$parameters`` is the attachment's
      effective parameters, ``$declarations`` its declarations, and the template's own jq file's
      functions are callable.

    ``$subject`` is the record's subject (``target_kind``, ``target_name``, ``kind``, ``key``) at every
    door. The whole document is validated against the new effective schema before anything is kept.
    """

    model_config = ConfigDict(extra="forbid")

    program: str = Field(min_length=1)
