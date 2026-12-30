"""How long a connector's connections live unused: its declared life, else the installation's."""

from __future__ import annotations

from datetime import timedelta

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.session_ttl import session_ttl

from .conftest import install, make_form_stdio_descriptor, make_oauth_descriptor

pytestmark = pytest.mark.usefixtures("fresh_connectors")


@pytest.fixture(autouse=True)
def _installation_life(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONNECTORS_MAX_SESSION_TTL", "7200")
    reset_all_settings()


@pytest.mark.parametrize("own", [timedelta(hours=1), timedelta(days=400)])
def test_a_declared_life_wins_below_and_above_the_installation_s(own: timedelta) -> None:
    install(make_oauth_descriptor().model_copy(update={"session_ttl": own}), make_form_stdio_descriptor())
    assert session_ttl("acme") == own
    assert session_ttl("widgets") == timedelta(hours=2)


def test_a_connector_held_no_more_reads_the_installation_s() -> None:
    install()
    assert session_ttl("acme") == timedelta(hours=2)
