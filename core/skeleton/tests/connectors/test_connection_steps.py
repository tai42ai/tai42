"""The connection-steps registry: one registration per connector, an ``external`` way's ``exchange``, the staging."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorWay, WayCredential
from tai42_contract.connectors.steps import Account, ConnectionSteps, ExternalCredential

from tai42_skeleton.connectors import connection_steps
from tai42_skeleton.connectors.providers import registry

from .conftest import install, make_form_http_descriptor


@pytest.fixture(autouse=True)
def _nothing_registered() -> Iterator[None]:
    with connection_steps.registrations_fresh():
        yield
    registry.reset_registry()


async def _exchange(code, extras, values, account) -> ExternalCredential:
    return ExternalCredential(account=Account())


def _with_an_external_way() -> ConnectorDescriptor:
    way = ConnectorWay(id="page", label="Page", page="connect", credential=WayCredential(kind="external"))
    return make_form_http_descriptor().model_copy(update={"ways": [way]})


def test_a_connector_s_steps_are_read_by_its_id():
    steps = ConnectionSteps(exchange=_exchange)
    connection_steps.register_connection_steps("httpsvc", steps)
    assert connection_steps.connection_steps("httpsvc") is steps
    assert connection_steps.exchange_step("httpsvc") is _exchange


def test_a_connector_with_no_registration_has_no_step():
    assert connection_steps.connection_steps("httpsvc") == ConnectionSteps()


def test_a_second_registration_for_a_connector_is_refused():
    connection_steps.register_connection_steps("httpsvc", ConnectionSteps())
    with pytest.raises(ValueError, match=r"^the connection steps of connector 'httpsvc' are already registered$"):
        connection_steps.register_connection_steps("httpsvc", ConnectionSteps())


def test_steps_with_no_exchange_are_refused_for_a_connector_with_an_external_way():
    install(_with_an_external_way())
    with pytest.raises(ValueError, match=r"^connector httpsvc: an external way needs an exchange step$"):
        connection_steps.register_connection_steps("httpsvc", ConnectionSteps())
    connection_steps.register_connection_steps("httpsvc", ConnectionSteps(exchange=_exchange))


def test_an_absent_exchange_step_is_refused_where_it_is_asked_for():
    with pytest.raises(ValueError, match=r"^connector httpsvc: an external way needs an exchange step$"):
        connection_steps.exchange_step("httpsvc")


def test_a_staged_build_s_steps_serve_only_once_committed():
    connection_steps.begin_staging()
    connection_steps.register_connection_steps("httpsvc", ConnectionSteps(exchange=_exchange))
    assert connection_steps.connection_steps("httpsvc").exchange is None
    connection_steps.commit_staging()
    assert connection_steps.connection_steps("httpsvc").exchange is _exchange


def test_an_aborted_build_leaves_the_steps_as_they_were():
    connection_steps.register_connection_steps("httpsvc", ConnectionSteps(exchange=_exchange))
    connection_steps.begin_staging()
    connection_steps.abort_staging()
    assert connection_steps.connection_steps("httpsvc").exchange is _exchange


def test_a_start_s_reset_clears_the_steps_its_imports_register_again():
    connection_steps.register_connection_steps("httpsvc", ConnectionSteps())
    connection_steps.reset_registry()
    connection_steps.register_connection_steps("httpsvc", ConnectionSteps())
