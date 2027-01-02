"""Resource operations — load a stored resource by id (``/api/resources/*``).

``get_resource_by_id`` loads a stored resource by its id/URL and optionally renders
it as a Jinja template, returning the loaded (and optionally rendered) content —
text or a :data:`~tai42_kit.media.MediaBlock`. It backs both methods of
``/api/resources/get`` — the ``GET`` fetch-as-is door (no ``kwargs``) and the
``POST`` render door — and the ``tai resources get`` CLI, a thin skin over the app's
resource manager (``load_file`` + ``render_templated_text``).

A READ door: it never mutates the store, so it is NOT destructive and stays outside
the admin-mutation deny-fence.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.media import MediaBlock
from tai42_kit.template.path_guard import UnsafeTemplatePathError

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.response_models.resources import ResourceContent
from tai42_skeleton.operations.template_door import template_door
from tai42_skeleton.template import ContentNotLoadableError
from tai42_skeleton.template.errors import SourceRefusedError


class ResourceGet(BaseModel):
    """Load a stored resource by ``resource_id``, optionally rendering it.

    When ``kwargs`` is omitted the loaded content is returned as-is (a
    template/text resource as its text, a document as extracted text, media as a
    ``MediaBlock``). When provided (any object, including ``{}``) the caller intends
    a render: text is rendered as a Jinja template with these variables; media
    cannot be rendered and is refused with a ``400``.
    """

    resource_id: str
    kwargs: dict[str, Any] | None = None


class ResourceGetQuery(BaseModel):
    """The fetch-as-is door's ``?resource_id=`` query.

    ``resource_id`` is REQUIRED — a client generated without it names no resource
    to load and is answered 400. Spec metadata only — the door parses its query
    at the HTTP edge.
    """

    resource_id: str = Field(min_length=1, description="The id (path) of the stored resource to load.")


@operation(
    summary="Load a stored resource by id, optionally rendering it",
    tags=["resources"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    request_model=ResourceGet,
    response_model=ResourceContent,
)
async def get_resource_by_id(resource_id: str, kwargs: dict[str, Any] | None = None) -> str | MediaBlock:
    """Load a stored resource by its id, optionally rendering it as a template.

    Args:
        resource_id: The id (path) of the resource to load.
        kwargs: When omitted, the resource's loaded content is returned
            as-is. When provided (any dict, incl. ``{}``), text is rendered as a
            Jinja template with these variables; media raises loudly (``400``).

    Returns:
        The loaded (and optionally rendered) content — text or a ``MediaBlock``.

    The ``POST /api/resources/get`` door renders. The ``GET`` door takes no ``kwargs`` and
    answers the loaded content unrendered. Text is what the loader reads from the stored
    file: a table, a page or a document answers the text extracted from it, not its source.

    A missing resource is a ``404``; a traversal-escaping id, an address content cannot be
    read from (an unsupported scheme, a malformed address, a host the URL guard blocks; the
    text says which), a stored object no loader can turn into text or media (an unsupported
    type, over the size cap, or text that is not UTF-8, an extractor's failure on the stored
    bytes), a render of media, or broken client-supplied Jinja is a ``400``. A deployment without
    the ``files`` extra answers a ``501``. Genuine storage/transport failures raise other types
    and propagate as a ``500``.
    """
    manager = tai42_app.storage.resource_manager
    try:
        async with template_door():
            content = await manager.load_file(resource_id)
    except (UnsafeTemplatePathError, SourceRefusedError) as exc:
        raise BadRequestError(str(exc)) from exc
    except FileNotFoundError as exc:
        raise NotFoundError(f"resource {resource_id!r} not found") from exc
    except ContentNotLoadableError as exc:
        raise BadRequestError(f"resource {resource_id!r} cannot be loaded: {exc}") from exc
    if kwargs is None:
        return content
    if isinstance(content, MediaBlock):
        raise BadRequestError(f"Cannot render media resource {resource_id!r} with kwargs.")
    try:
        return await manager.render_templated_text(TemplatedText(content=content, kwargs=kwargs))
    except TemplateRenderError as exc:
        raise BadRequestError(f"resource {resource_id!r} {exc}") from exc
