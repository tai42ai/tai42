"""A folder of stored files a template names: written whole under its ``name``, its files pinned by the save."""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Generator
from typing import Any, Final

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    SerializerFunctionWrapHandler,
    model_serializer,
)
from pydantic_core import CoreSchema

# The vendor-extension key the ``StoredFolder`` type stamps on its own generated JSON schema.
STORED_FOLDER_ANNOTATION_KEY = "x-tai42-stored-folder"

# The key a folder's dumped mapping carries, inside a collection, naming its place in the collection.
STORED_FOLDER_ORDINAL_KEY: Final = "x-tai42-stored-folder-ordinal"

_collected: contextvars.ContextVar[list[StoredFolder] | None] = contextvars.ContextVar(
    "collected_stored_folders", default=None
)


@contextlib.contextmanager
def collected_stored_folders() -> Generator[list[StoredFolder]]:
    """Every ``StoredFolder`` serialized inside the block, in dump order, each mapping stamped with its ordinal.

    The collection is the current context's, so every nested dump a serializer makes inside the
    block reaches it, and a concurrent task collects its own.
    """
    found: list[StoredFolder] = []
    reset = _collected.set(found)
    try:
        yield found
    finally:
        _collected.reset(reset)


class StoredFolder(BaseModel):
    """Every stored file whose id begins with ``<source>/``, written under ``<name>/``.

    ``files`` is the platform's: the ids the save resolved, which a read returns and no request
    carries, so a request body's schema holds ``name`` and ``source`` alone. Its schema carries
    the mark in both modes, so a reader of a kind's schema finds the type by it, never by a title.

    A folder a kind's own serializer writes by hand or as text, or through a subclass whose own
    serializer replaces this type's, is no stored folder in the stored form: no files are pinned to it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_extra={STORED_FOLDER_ANNOTATION_KEY: True})

    name: str
    source: str = Field(min_length=1)
    files: list[str] | None = None

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, Any]:
        """Leave ``files`` out of the validation-mode schema: a request never carries it."""
        json_schema = handler(schema)
        if handler.mode == "validation":
            handler.resolve_ref_schema(json_schema)["properties"].pop("files")
        return json_schema

    # Unannotated: an annotated return type would replace the serialization-mode JSON schema.
    @model_serializer(mode="wrap")
    def _collected_dump(self, handler: SerializerFunctionWrapHandler):
        """This folder's dump; inside :func:`collected_stored_folders`, collected and stamped with its ordinal."""
        dumped = handler(self)
        found = _collected.get()
        if found is not None:
            dumped[STORED_FOLDER_ORDINAL_KEY] = len(found)
            found.append(self)
        return dumped


__all__ = [
    "STORED_FOLDER_ANNOTATION_KEY",
    "STORED_FOLDER_ORDINAL_KEY",
    "StoredFolder",
    "collected_stored_folders",
]
