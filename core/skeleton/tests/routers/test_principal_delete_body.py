"""The principal delete's route reads its one optional choice from the request's body, which may be absent."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.access_control.models import AccessPolicy

from tai42_skeleton.operations import principals as principals_ops
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.routers import principals as router


@pytest.fixture
def removals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Every removal the route asked for: its principal and its choice."""
    asked: list[tuple[Any, ...]] = []

    async def administrator() -> Caller:
        return Caller(caller_id="root", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    class _Principals:
        async def get_principal(self, user_id: str) -> dict[str, Any]:
            return {"user_id": user_id}

    async def remove(user_id: str, owned: str | None, *, person: str | None = None) -> None:
        asked.append((user_id, owned))

    monkeypatch.setattr(principals_ops, "resolve_caller", administrator)
    monkeypatch.setattr(principals_ops, "access_control_store", _Principals)
    monkeypatch.setattr(principals_ops.principal_lifecycle, "delete_principal", remove)
    return asked


def _delete(content: str) -> Any:
    path = "/api/auth/principals/{user_id}"
    app = Starlette(routes=[Route(path, router.delete_principal, methods=["DELETE"])])
    return TestClient(app).request("DELETE", path.format(user_id="usr-1"), content=content)


@pytest.mark.parametrize(
    ("content", "owned"),
    [
        ("", None),
        ("{}", None),
        ('{"owned": null}', None),
        ('{"owned": "keep"}', "keep"),
        ('{"owned": "delete"}', "delete"),
    ],
)
def test_the_choice_is_the_body_s_and_a_request_with_none_makes_none(
    removals: list[tuple[Any, ...]], content: str, owned: str | None
) -> None:
    assert _delete(content).status_code == 200
    assert removals == [("usr-1", owned)]


@pytest.mark.parametrize("content", ['{"owned": "pass"}', '{"owned": true}', '{"keep": true}'])
def test_a_body_that_is_no_choice_is_refused_with_nothing_removed(
    removals: list[tuple[Any, ...]], content: str
) -> None:
    refused = _delete(content)
    assert refused.status_code == 422
    assert "invalid request body" in refused.text
    assert removals == []
