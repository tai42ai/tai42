"""The principals doors answer an end nobody can receive as a conflict, in the refusal's own words."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.accounts.errors import PrincipalEndRefusedError

from tai42_skeleton.operations import principals as ops
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.operations.errors import ConflictError

_REFUSAL = "principal usr-1 holds 2 things and no administrator is bound to receive them"


@pytest.fixture(autouse=True)
def refused(monkeypatch: pytest.MonkeyPatch) -> None:
    async def admin() -> Caller:
        return Caller(caller_id="root", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    class _Principals:
        async def get_principal(self, user_id: str) -> dict[str, Any]:
            return {"user_id": user_id}

    async def unclaimed(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise PrincipalEndRefusedError(_REFUSAL)

    monkeypatch.setattr(ops, "resolve_caller", admin)
    monkeypatch.setattr(ops, "access_control_store", _Principals)
    monkeypatch.setattr(ops, "_refuse_if_claimed", unclaimed)
    monkeypatch.setattr(ops.principal_lifecycle, "set_principal_disabled", refuse)
    monkeypatch.setattr(ops.principal_lifecycle, "delete_principal", refuse)


async def test_a_disable_nobody_can_receive_is_a_conflict() -> None:
    with pytest.raises(ConflictError, match=f"^{_REFUSAL}$"):
        await ops.update_principal("usr-1", disabled=True)


async def test_a_removal_nobody_can_receive_is_a_conflict() -> None:
    with pytest.raises(ConflictError, match=f"^{_REFUSAL}$"):
        await ops.delete_principal("usr-1")
