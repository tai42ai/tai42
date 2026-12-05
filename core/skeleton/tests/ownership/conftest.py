"""The owner-standing suites' access-control database."""

from __future__ import annotations

import pytest

from ..access_control.conftest import FakeAccessControlPg, install_access_control_on


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """Access control on over a fake access-control database holding ``alice`` and the disabled ``bob``."""
    fake = FakeAccessControlPg()
    fake.add_principal("alice")
    fake.add_principal("bob", disabled=True)
    return install_access_control_on(monkeypatch, fake)
