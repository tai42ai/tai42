"""The test-only tools: ``answer_probe`` gives a named answer, with no schema; ``named_probe``,
``raw_probe`` and ``encoded_probe`` a model each declares.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tests.tools._answer_cases import CASES, RUNS, EncodedRaw, Named, Raw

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
