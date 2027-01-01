"""Tools that turn a file into another format, each by the one way a conversion ends.

A tool takes the file as its served reference and opens nothing: a text names the reference it was given, so a test
reads which tool ran and on which file. Registers at import; loaded only by the stacks that select it.
"""

from __future__ import annotations

import os

from fastmcp.utilities.types import File, Image
from tai42_contract.app import tai42_app

from tai42_e2e_fixtures.media_results import fastmcp_file, fastmcp_image
from tai42_e2e_fixtures.probe_record import push_probe_record


@tai42_app.tools.tool(tags={"e2e"})
def e2e_convert_to_text(source: str) -> str:
    """Answer ``"text of <source>"``."""
    return f"text of {source}"


@tai42_app.tools.tool(tags={"e2e"})
def e2e_convert_to_picture(source: str) -> Image:
    """Answer a PNG, whatever ``source`` is."""
    return fastmcp_image()


@tai42_app.tools.tool(tags={"e2e"})
def e2e_convert_to_another_type(source: str) -> File:
    """Answer a PDF, whatever ``source`` is: declared for any other format, a type it was not asked for."""
    return fastmcp_file()


@tai42_app.tools.tool(tags={"e2e"})
def e2e_convert_failing(source: str) -> str:
    """Always raise, naming ``source``."""
    raise RuntimeError(f"e2e_convert_failing cannot read {source}")


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_convert_counted(source: str) -> str:
    """Answer ``"counted text of <source>"`` and record the call under ``source``, one probe record per call."""
    await push_probe_record(source, {"value": source, "pid": os.getpid()})
    return f"counted text of {source}"


@tai42_app.tools.tool(tags={"e2e"})
def e2e_convert_with_query(document: str, query: str = "") -> str:
    """Answer ``"text of <document> for <query>"``: two string arguments, either of which could take the file."""
    return f"text of {document} for {query}"


__all__ = [
    "e2e_convert_counted",
    "e2e_convert_failing",
    "e2e_convert_to_another_type",
    "e2e_convert_to_picture",
    "e2e_convert_to_text",
    "e2e_convert_with_query",
]
