"""The isolation the fake sandbox provider claims to give its sessions.

A host process is confined to nothing, so the provider offers no isolation of its own. ``SANDBOX_FAKE_ISOLATION``
names one it claims all the same, for a stack that stands for a deployment whose provider isolates.
"""

from __future__ import annotations

import os
from typing import Final

from tai42_contract.sandbox import ProviderCapabilities

ISOLATION_SETTING: Final = "SANDBOX_FAKE_ISOLATION"


def with_claimed_isolation(offered: ProviderCapabilities) -> ProviderCapabilities:
    """``offered`` with the isolation the setting names beside its own; ``offered`` itself where it names none."""
    claimed = os.environ.get(ISOLATION_SETTING, "")
    if not claimed:
        return offered
    return ProviderCapabilities.model_validate({**offered.model_dump(), "isolation": {*offered.isolation, claimed}})


__all__ = ["ISOLATION_SETTING", "with_claimed_isolation"]
