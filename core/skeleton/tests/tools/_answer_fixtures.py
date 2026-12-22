"""The test-only tools: ``answer_probe`` gives a named answer, with no schema; ``named_probe``,
``raw_probe`` and ``encoded_probe`` a model each declares; ``spelled_probe`` a member of the enum it
declares; ``self_calling_probe`` answers what a call of itself answers; ``deep_list_probe`` and
``deep_mapping_probe`` a nesting as deep as asked, as the list or the object each declares.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tests.tools._answer_cases import CASES, RUNS, EncodedRaw, Named, Raw, Spelled, nested, nested_lists

from .conftest import retry_policy


@tai42_app.tools.tool(retry=retry_policy(retryable=(ErrorKind.BAD_INPUT,)))
def answer_probe(case: str):
    """Answer the case named ``case``."""
    RUNS.append(case)
    return CASES[case]()


@tai42_app.tools.tool
def named_probe() -> Named:
    """Answer one count."""
    return Named(theCount=1)


@tai42_app.tools.tool
def raw_probe() -> Raw:
    """Answer text bytes."""
    return Raw(raw=b"hi")


@tai42_app.tools.tool
def encoded_probe() -> EncodedRaw:
    """Answer bytes that are no text."""
    return EncodedRaw(raw=b"\xfb\xff")


@tai42_app.tools.tool
def spelled_probe() -> Spelled:
    """Answer a member of an enum of bytes."""
    return Spelled.HI


@tai42_app.tools.tool
async def self_calling_probe(inner: bool = False) -> Any:
    """Answer a lone surrogate when ``inner``, else what a call of this tool with ``inner`` answers."""
    if inner:
        return {"k": "a\ud83d"}
    return await tai42_app.tools.run_tool("self_calling_probe", {"inner": True})


@tai42_app.tools.tool
def deep_list_probe(levels: int) -> list:
    """Answer ``levels`` lists, each holding the next."""
    return nested_lists(levels)


@tai42_app.tools.tool
def deep_mapping_probe(levels: int) -> dict:
    """Answer ``levels`` mappings, each holding the next."""
    return nested(levels)
