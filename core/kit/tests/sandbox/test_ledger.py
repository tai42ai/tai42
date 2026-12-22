"""The ledger's scripts, the session rows' and the environment rows', driven against an in-process Redis with Lua."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from tai42_kit.sandbox.ledger import LedgerStore
from tai42_kit.sandbox.settings import sandbox_settings

from .environment_ledger_cases import ENVIRONMENT_LEDGER_CASES
from .ledger_cases import LEDGER_CASES


@pytest.mark.parametrize("case", LEDGER_CASES, ids=lambda case: case.__name__)
async def test_the_ledger(ledger_redis: Any, case: Callable[[LedgerStore], Awaitable[None]]) -> None:
    await case(LedgerStore(settings=sandbox_settings))


@pytest.mark.parametrize("case", ENVIRONMENT_LEDGER_CASES, ids=lambda case: case.__name__)
async def test_the_environment_ledger(ledger_redis: Any, case: Callable[[LedgerStore], Awaitable[None]]) -> None:
    await case(LedgerStore(settings=sandbox_settings))
