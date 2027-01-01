"""The ``document_link_to_text`` builtin: read a document by its link and return its text.

A thin shim over the app's ``resource_manager`` — it delegates to
:meth:`ResourceManager.load_file`, which resolves the source, detects the type with
Magika, and extracts text or passes media through as a ``MediaBlock``. The
type-detection deps are the opt-in ``files`` extra:
``pip install 'tai42-skeleton[files]'``; without it the tool raises the
``501`` ``NotSupportedError`` naming that install line.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_kit.media import MediaBlock

from tai42_skeleton.operations.template_door import template_door


@tai42_app.tools.tool(tags={"files"})
async def document_link_to_text(source: str) -> str | MediaBlock:
    """Read a document and return its text.

    Args:
        source: A link (``http(s)``), a ``data:`` address, a stored file's key, or the
            served reference of a file of this deployment.

    Returns:
        The text of a PDF, Word, Excel, PowerPoint, CSV or other text file. A picture or
        a sound is returned as it is.
    """
    async with template_door():
        return await tai42_app.storage.resource_manager.load_file(source)
