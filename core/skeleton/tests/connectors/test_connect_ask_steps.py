"""The connect-ask steps: registered through the connections facade, read in registration order, once each."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.connectors import ConnectAsk, ConnectionRecord

from tai42_skeleton.app.instance import build_app
from tai42_skeleton.connectors import connect_ask_steps


@pytest.fixture(autouse=True)
def _no_steps() -> Iterator[None]:
    with connect_ask_steps.registrations_fresh():
        yield


async def _first(record: ConnectionRecord, ask: ConnectAsk) -> None:
    return None


async def _second(record: ConnectionRecord, ask: ConnectAsk) -> None:
    return None


def test_the_facade_registers_each_step_and_the_read_answers_them_in_registration_order() -> None:
    with tai42_app.bound(build_app()):
        tai42_app.connectors.register_connect_ask_step(_second)
        tai42_app.connectors.register_connect_ask_step(_first)
    assert connect_ask_steps.connect_ask_steps() == (_second, _first)


def test_a_step_registered_twice_in_one_generation_is_refused() -> None:
    connect_ask_steps.register_connect_ask_step(_first)
    with pytest.raises(ValueError, match="already registered"):
        connect_ask_steps.register_connect_ask_step(_first)
    assert connect_ask_steps.connect_ask_steps() == (_first,)


def test_a_start_s_reset_clears_the_steps_its_imports_register_again() -> None:
    connect_ask_steps.register_connect_ask_step(_first)
    connect_ask_steps.reset_registry()
    assert connect_ask_steps.connect_ask_steps() == ()


def test_a_staged_build_s_steps_serve_only_once_committed() -> None:
    connect_ask_steps.register_connect_ask_step(_first)
    connect_ask_steps.begin_staging()
    connect_ask_steps.reset_registry()
    connect_ask_steps.register_connect_ask_step(_second)
    assert connect_ask_steps.connect_ask_steps() == (_first,)
    connect_ask_steps.commit_staging()
    assert connect_ask_steps.connect_ask_steps() == (_second,)
