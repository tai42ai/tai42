"""A folder of stored files a template names: written whole under its ``name``, its files pinned by the save."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    model_validator,
)
from pydantic_core import CoreSchema

# The vendor-extension key the ``StoredFolder`` type stamps on its own generated JSON schema.
STORED_FOLDER_ANNOTATION_KEY = "x-tai42-stored-folder"

# The validation-context key of a list to which a validation appends each ``StoredFolder`` it
# builds, as ``(its input, the folder)``.
STORED_FOLDERS_BUILT_KEY = "tai42.stored_folders_built"


class StoredFolder(BaseModel):
    """Every stored file whose id begins with ``<source>/``, written under ``<name>/``.

    ``files`` is the platform's: the ids the save resolved, which a read returns and no request
    carries, so a request body's schema holds ``name`` and ``source`` alone. Its schema carries
    the mark in both modes, so a reader of a kind's schema finds the type by it, never by a title.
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

    @model_validator(mode="wrap")
    @classmethod
    def _report_built(cls, value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo) -> StoredFolder:
        """Where the context holds a list under :data:`STORED_FOLDERS_BUILT_KEY`, append ``(value, the folder)``."""
        folder = handler(value)
        context: object = info.context
        if isinstance(context, Mapping):
            built = cast("Mapping[str, list[tuple[object, StoredFolder]]]", context).get(STORED_FOLDERS_BUILT_KEY)
            if built is not None:
                built.append((value, folder))
        return folder


__all__ = ["STORED_FOLDERS_BUILT_KEY", "STORED_FOLDER_ANNOTATION_KEY", "StoredFolder"]
