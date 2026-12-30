"""The fake sandbox provider's capabilities claim the isolation its setting names, beside their own."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_contract.sandbox import ProviderCapabilities

from tai42_e2e_fixtures.sandbox_isolation import ISOLATION_SETTING, with_claimed_isolation

pytestmark = pytest.mark.needs("no-stack")

_OFFERED = ProviderCapabilities(tiers=frozenset({"egress"}), isolation=frozenset({"none"}), create_env=True)


def test_the_setting_unset_leaves_what_the_provider_offers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ISOLATION_SETTING, raising=False)
    assert with_claimed_isolation(_OFFERED) is _OFFERED


def test_the_isolation_named_is_offered_beside_the_provider_s_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ISOLATION_SETTING, "container")
    claimed = with_claimed_isolation(_OFFERED)
    assert claimed.isolation == {"none", "container"}
    assert claimed.model_copy(update={"isolation": _OFFERED.isolation}) == _OFFERED


def test_an_isolation_no_session_has_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ISOLATION_SETTING, "hut")
    with pytest.raises(ValidationError):
        with_claimed_isolation(_OFFERED)
