"""Operations for the state-template collection, ``/api/state-templates*``.

A state template is installed and deleted with the jq file its programs call, through the states facet
(:mod:`~tai42_skeleton.states.template_install`): one checked jq library write holds the fleet's library lock, the
library the file makes is verified, the document's programs compile against it, and the file is written right before
the document, under the states attachments lock. These doors shape the request and answer each refusal with its
status.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states import StateTemplateDocument, WriteOrigin
from tai42_kit.utils.data.jq_errors import JqLibraryError

from tai42_skeleton.jq_library.writes import template_library_file
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import ConflictError, NotFoundError, NotSupportedError, ValidationRejectedError
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.response_models.states import (
    StateDeleteResult,
    StateTemplateCatalog,
    StateTemplateInstall,
    StateTemplatePutQuery,
    StateTemplatePutRequest,
    StateTemplatePutResponse,
)
from tai42_skeleton.operations.states_door import parse_migration, states_door, states_facet
from tai42_skeleton.operations.template_door import template_door
from tai42_skeleton.ownership.check import acting_owns
from tai42_skeleton.states.views import with_owner_names
from tai42_skeleton.template.errors import NoStorageProviderError


@operation(
    summary="List state templates",
    tags=["states"],
    errors=[NotSupportedError],
    response_model=StateTemplateCatalog,
)
async def list_state_templates() -> list[dict[str, Any]]:
    """The state-template documents (the reusable schema fragments) in the caller's reach, with the catalog columns.

    ``attached_to_own`` and ``attached_to_others`` (the number of the caller's states and of others' states it is
    attached on), ``delete_refusal`` (why the caller's delete of it is refused: it is not theirs, or it is attached;
    else ``null``), ``shipped_default`` (whether it is an unedited shipped default), its owner, whether it
    is enabled and whom it is shared with.
    """
    with states_door():
        return await with_owner_names(await states_facet().list_templates_catalog())


@operation(
    summary="Get a state template",
    tags=["states"],
    errors=[NotSupportedError, RecordOutOfReachError],
    response_model=StateTemplateInstall,
)
async def get_state_template(name: str) -> dict[str, Any]:
    """One state template by name with its jq file, in the shape the upload takes.

    ``document`` is the template document and ``jq`` the text of its jq file, ``None`` when it has none: as its owner
    typed it to the owner, the rendered copy the library runs to everyone else.
    """
    with states_door():
        stored = await states_facet().owned_template(name)
    typed = acting_owns(stored.ownership)
    return {
        "document": stored.document.model_dump(),
        "jq": stored.jq_source if typed else await template_library_file(name),
    }


@operation(
    summary="Create or replace a state template and its jq file",
    tags=["states"],
    destructive=True,
    errors=[
        NotSupportedError,
        NoStorageProviderError,
        ValidationRejectedError,
        ConflictError,
        UnavailableError,
        *OWNER_ACT_ERRORS,
    ],
    request_model=StateTemplatePutRequest,
    query_model=StateTemplatePutQuery,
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
    template's jq library file; without it the template has none, and a replace removes the one it had. The file and
    each program of the document's ``template_jq`` are rendered once, as the caller, and run as rendered until the
    next save. The file's defs, and the document's programs against the library with this file, are compiled before
    anything is written.

    A replace recomposes the schema of every state the template is attached to. A state whose stored records the new
    schema removes or narrows a field of, or does not fit, refuses the whole replace by name, unless ``migration``
    (``{"program": "<jq>"}``) rewrites them: the program runs once per stored document of every attached state, where
    ``.`` is the part of the document at the attach path, ``$subject`` its subject, ``$parameters`` the attachment's
    parameters and ``$declarations`` its declarations, and emits that part in the new shape. Every state is rewritten in
    one transaction, or nothing changes.
    ``version`` answers the template's new version and ``migrated`` how many documents were rewritten over all states.
    """
    doc = validate_body(
        StateTemplateDocument, {**document, "name": name}, "template document", error=ValidationRejectedError
    )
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
    errors=[NotSupportedError, NotFoundError, ConflictError, ValidationRejectedError, *OWNER_ACT_ERRORS],
    response_model=StateDeleteResult,
)
async def delete_state_template(name: str) -> dict[str, Any]:
    """Delete a state-template document and its jq file.

    Refused while the template is attached and while a stored object names its file; nothing is deleted then.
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
