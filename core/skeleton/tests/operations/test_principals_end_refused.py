"""The principals doors answer an end nobody can receive as a conflict, in its own words, and gate its reading."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.accounts import OwnedChoice
from tai42_contract.accounts.errors import PrincipalEndRefusedError

from tai42_skeleton.operations import principals as ops
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.operations.errors import ConflictError, ForbiddenError, NotFoundError

_REFUSAL = "the end of principal usr-1 has 2 things to settle and no administrator is bound to perform it"


@pytest.fixture(autouse=True)
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Every guarded act the doors asked for, each of them refused; its positional arguments."""
    asked: list[tuple[Any, ...]] = []

    async def admin() -> Caller:
        return Caller(caller_id="root", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    class _Principals:
        async def get_principal(self, user_id: str) -> dict[str, Any]:
            return {"user_id": user_id}

    async def unclaimed(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        asked.append(_args)
        raise PrincipalEndRefusedError(_REFUSAL)

    monkeypatch.setattr(ops, "resolve_caller", admin)
    monkeypatch.setattr(ops, "access_control_store", _Principals)
    monkeypatch.setattr(ops, "_refuse_if_claimed", unclaimed)
    monkeypatch.setattr(ops.principal_lifecycle, "set_principal_disabled", refuse)
    monkeypatch.setattr(ops.principal_lifecycle, "delete_principal", refuse)
    return asked


async def test_a_disable_nobody_can_receive_is_a_conflict() -> None:
    with pytest.raises(ConflictError, match=f"^{_REFUSAL}$"):
        await ops.update_principal("usr-1", disabled=True)


@pytest.mark.parametrize("owned", [None, "keep", "delete"])
async def test_a_removal_nobody_can_receive_is_a_conflict(
    asked: list[tuple[Any, ...]], owned: OwnedChoice | None
) -> None:
    with pytest.raises(ConflictError, match=f"^{_REFUSAL}$"):
        await ops.delete_principal("usr-1", owned)
    assert asked == [("usr-1", owned)]


async def test_what_a_removal_would_do_is_read_by_an_administrator_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    async def member() -> Caller:
        return Caller(caller_id="usr-2", policy=AccessPolicy(scopes=["read"]), is_admin=False, owner_claim=None)

    monkeypatch.setattr(ops, "resolve_caller", member)
    with pytest.raises(ForbiddenError):
        await ops.read_principal_end("usr-1")


async def test_what_the_removal_of_no_principal_would_do_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    class _NoPrincipal:
        async def get_principal(self, _user_id: str) -> None:
            return None

    monkeypatch.setattr(ops, "access_control_store", _NoPrincipal)
    with pytest.raises(NotFoundError, match=r"^principal not found: 'usr-1'$"):
        await ops.read_principal_end("usr-1")
