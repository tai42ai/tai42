"""Access control on over a fixed set of principal rows, for the write clamp's addressee reads."""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control.models import PrincipalKind

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control import settings as settings_module


def principal_rows(monkeypatch: pytest.MonkeyPatch, kinds: Mapping[str, PrincipalKind]) -> list[str]:
    """Answer ``get_principal`` from ``kinds`` (principal id to kind) with access control on; return the reads made."""
    reads: list[str] = []

    async def _get_principal(user_id: str) -> dict[str, Any] | None:
        reads.append(user_id)
        kind = kinds.get(user_id)
        return None if kind is None else {"user_id": user_id, "kind": kind}

    monkeypatch.setattr(management, "get_principal", _get_principal)
    monkeypatch.setattr(settings_module, "access_control_settings", lambda: SimpleNamespace(enable=True))
    return reads
