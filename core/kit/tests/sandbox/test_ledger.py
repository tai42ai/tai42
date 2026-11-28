"""The ledger's scripts, driven against an in-process Redis with Lua: every change fenced by the hold."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from tai42_kit.sandbox.ledger import LedgerStore, SessionLedger
from tai42_kit.sandbox.settings import sandbox_settings

from .ledger_cases import LEDGER_CASES


@pytest.mark.parametrize("case", LEDGER_CASES, ids=lambda case: case.__name__)
async def test_the_ledger(ledger_redis: Any, case: Callable[[SessionLedger], Awaitable[None]]) -> None:
    await case(SessionLedger(LedgerStore(settings=sandbox_settings)))
