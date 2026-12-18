"""Operations for the state-template collection, ``/api/state-templates*``.

A state template is installed and deleted with the jq file its programs call, through the states facet
(:mod:`~tai42_skeleton.states.template_install`): one checked jq library write holds the fleet's library lock, the
library the file makes is verified, every stored template's programs and the document's own compile against it,
and the file is written right before the document, under the states attachments lock. These doors shape the
request and answer each refusal with its status.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pydantic import ValidationError
from tai42_contract.errors import UnavailableError
from tai42_contract.states import StateTemplateDocument, WriteOrigin
from tai42_kit.utils.data.jq_errors import JqLibraryError

from tai42_skeleton.jq_library import template_library_file
from tai42_skeleton.operations import (
    ConflictError,
    NotFoundError,
    NotSupportedError,
    ValidationRejectedError,
    operation,
)
from tai42_skeleton.operations.response_models.states import (
    StateDeleteResult,
    StateTemplateCatalog,
    StateTemplateInstall,
    StateTemplatePutRequest,
    StateTemplatePutResponse,
)
from tai42_skeleton.operations.states_door import parse_migration, states_door, states_facet
from tai42_skeleton.operations.template_door import template_door
from tai42_skeleton.template.errors import NoStorageProviderError


@operation(
    summary="List state templates",
    tags=["states"],
    errors=[NotSupportedError],
    response_model=StateTemplateCatalog,
)
async def list_state_templates() -> list[dict[str, Any]]:
    """Every platform state-template document (the reusable schema fragments), each with the catalog columns.

    ``attached_to`` (the number of states it is attached on) and ``shipped_default``
    (whether it is an unedited shipped default).
    """
    with states_door():
        return await states_facet().list_templates_catalog()


@operation(
    summary="Get a state template",
    tags=["states"],
    errors=[NotSupportedError, NotFoundError],
    response_model=StateTemplateInstall,
)
async def get_state_template(name: str) -> dict[str, Any]:
    """One state template by name with its jq file, in the shape the upload takes.

    ``document`` is the template document and ``jq`` the stored text of its jq file, ``None`` when it has none.
    """
    with states_door():
        doc = await states_facet().get_template(name)
    if doc is None:
        raise NotFoundError(f"no state template named {name!r}")
    return {"document": doc.model_dump(), "jq": await template_library_file(name)}


@operation(
    summary="Create or replace a state template and its jq file",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NoStorageProviderError, ValidationRejectedError, ConflictError, UnavailableError],
    request_model=StateTemplatePutRequest,
    response_model=StateTemplatePutResponse,
)
async def put_state_template(
    name: str,
    document: dict[str, Any],
    jq: str | None = None,
    migration: dict[str, Any] | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Upload a state-template document and the jq file its programs call; the ``name`` is taken from the path.

    An existing name without ``replace`` is refused so an overwrite is deliberate. ``jq`` is stored as the
    template's jq library file; without it the template has none, and a replace removes the one it had. The
    library with this file is verified, the document's programs and every other stored template's compile against
    it, before anything is written.

    A replace recomposes the schema of every state the template is attached to. A state whose stored records the new
    schema removes or narrows a field of, or does not fit, refuses the whole replace by name, unless ``migration``
    (``{"program": "<jq>"}``) rewrites them: the program runs once per stored document of every attached state, where
    ``.`` is the part of the document at the attach path, ``$subject`` its subject and ``$parameters`` the attachment's
    parameters, and emits that part in the new shape. Every state is rewritten in one transaction, or nothing changes.
    ``version`` answers the template's new version and ``migrated`` how many documents were rewritten over all states.
    """
    try:
        doc = StateTemplateDocument.model_validate({**document, "name": name})
    except ValidationError as exc:
        raise ValidationRejectedError(f"invalid template document: {exc.errors(include_url=False)}") from exc
    rewrite = parse_migration(migration)
    with states_door(), _library_door():
        async with template_door():
            saved = await states_facet().put_template(
                doc, jq=jq, replace=replace, migration=rewrite, origin=WriteOrigin()
            )
    return {**saved.template.model_dump(), "version": saved.version, "migrated": saved.migrated}


@operation(
    summary="Delete a state template and its jq file",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, NotFoundError, ConflictError, ValidationRejectedError],
    response_model=StateDeleteResult,
)
async def delete_state_template(name: str) -> dict[str, Any]:
    """Delete a state-template document and its jq file.

    Refused while the template is attached, while another jq library file or stored template calls a def its file
    defines, and while a stored object names its file; nothing is deleted then.
    """
    with states_door(), _library_door():
        async with template_door():
            await states_facet().delete_template(name)
    return {"deleted": True, "name": name}


@contextmanager
def _library_door() -> Iterator[None]:
    """A refused jq library write is a ``422``."""
    try:
        yield
    except JqLibraryError as exc:
        raise ValidationRejectedError(str(exc)) from exc
