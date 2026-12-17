"""Every registered checkpoint store as a test parameter: the ones that need a real backend run in the ``integration``
pass, the rest in the unit pass."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.llm.checkpoint import checkpoint_providers

_REAL_BACKEND_STORES: frozenset[str] = frozenset({"redis", "postgres"})


def checkpoint_store_params() -> list[Any]:
    """The registered stores' names, each real-backend one marked ``integration``."""
    return [
        pytest.param(name, marks=pytest.mark.integration) if name in _REAL_BACKEND_STORES else name
        for name in checkpoint_providers()
    ]
