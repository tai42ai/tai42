"""The test-only tools: ``answer_probe`` gives a named answer, with no schema; ``named_probe`` a model
it declares.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tests.tools._answer_cases import CASES, RUNS, Named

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
