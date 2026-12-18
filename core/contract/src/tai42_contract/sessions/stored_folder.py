"""A folder of stored files a template names: written whole under its ``name``, its files pinned by the save."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, GetJsonSchemaHandler
from pydantic_core import CoreSchema


def _absent(value: object) -> bool:
    return value is None


class StoredFolder(BaseModel):
    """Every stored file whose id begins with ``<source>/``, written under ``<name>/``.

    A request names its folder by ``source`` or names an installed skill by ``item``; which one it
    gives is the save's rule, not this model's. ``version``, an installed skill's ``source`` and
    ``files`` are the platform's: the save resolves them, a read returns them and no request carries
    them, so a request body's schema holds ``name``, ``source`` and ``item`` alone. A person's
    folder carries no ``item`` or ``version``, so neither is written out where absent.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    item: str | None = Field(default=None, min_length=1, exclude_if=_absent)
    version: str | None = Field(default=None, exclude_if=_absent)
    source: str | None = Field(default=None, min_length=1)
    files: list[str] | None = None

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, Any]:
        """Leave ``version`` and ``files`` out of the validation-mode schema: a request never carries them."""
        json_schema = handler(schema)
        if handler.mode == "validation":
            properties = handler.resolve_ref_schema(json_schema)["properties"]
            for member in ("version", "files"):
                properties.pop(member)
        return json_schema


__all__ = ["StoredFolder"]
