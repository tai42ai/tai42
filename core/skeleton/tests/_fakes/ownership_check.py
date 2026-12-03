"""The one ownership check under test: a stand-in admitting every use, and the ownership rule turned on or off."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.access_control.settings import AccessControlSettings


async def admit_every_use(*_args: Any, **_kwargs: Any) -> None:
    """Admit the act asked, whatever the record and the acting principal."""
    return None


async def every_registered_preset() -> set[str]:
    """Every preset the live preset manager holds: each one usable, whatever its record."""
    from tai42_skeleton.app.instance import app

    return set(app.preset_manager.registered_names())


def set_ownership_gate(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    """The ownership rule as access control ``enable`` has it: off, the deployment's own principal owns every record."""
    settings = AccessControlSettings(enable=enable)
    monkeypatch.setattr("tai42_skeleton.ownership.check.access_control_settings", lambda: settings)
    monkeypatch.setattr("tai42_skeleton.ownership.standing.access_control_settings", lambda: settings)
    monkeypatch.setattr("tai42_skeleton.storage.everyone_shared.access_control_settings", lambda: settings)
