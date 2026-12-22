"""The process app's boot entered on a manifest and stopped at one of its steps, the steps before it run."""

from __future__ import annotations

from typing import NoReturn

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.app.lifecycle import lifespan
from tai42_skeleton.manifest import Manifest


class BootStoppedError(Exception):
    """Raised by the boot in place of the step it is stopped at."""


async def boot_stopped_at(monkeypatch: pytest.MonkeyPatch, step: str, manifest: Manifest) -> None:
    """Boot the process app on ``manifest`` up to its method ``step``, which raises in its place.

    The deployment's invariants are not checked. The boot joins the bus a serve worker builds; the
    bus the app held before is its again after. A boot that raises before ``step`` raises that.
    """
    monkeypatch.setattr(lifespan, "_require_deployment_invariants", lambda _manifest: None)

    # Raises at the call, so it stands in for a synchronous step and an awaited one alike.
    def _stopped(*_args: object) -> NoReturn:
        raise BootStoppedError

    # Patched on the class: an instance patch's undo leaves the bound method on the instance,
    # shadowing every later patch of the class's method.
    monkeypatch.setattr(type(instance.app), step, _stopped)
    held = instance.app._bus
    instance.app._bus = None
    try:
        with pytest.raises(BootStoppedError):
            async with instance.app.app_context(manifest):
                pytest.fail(f"the boot ran past {step}")
    finally:
        instance.app._bus = held
