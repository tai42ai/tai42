"""The existence view's and its three acts' operations: an administrator's alone, each answer's shape."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from tai42_contract.access_control.models import AccessPolicy
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations import team_things as ops
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.operations.errors import BadRequestError, ForbiddenError
from tai42_skeleton.ownership.team_thing_refusals import TeamThingOutOfReachError
from tai42_skeleton.ownership.team_thing_transfer import TransferredThing

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.team_kinds import ADMIN, MAKER, TeamKindStore, installed_team_kinds


def _caller(*, is_admin: bool) -> Caller:
    return Caller(caller_id=ADMIN, policy=AccessPolicy(scopes=["*"]), is_admin=is_admin, owner_claim=None)


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, TeamKindStore]]:
    async def _admin() -> Caller:
        return _caller(is_admin=True)

    monkeypatch.setattr(ops, "resolve_caller", _admin)
    installed = installed_team_kinds(monkeypatch)
    set_ownership_gate(monkeypatch, enable=True)
    with bound_caller_identity(ADMIN, is_admin=True):
        yield installed
    reset_all_settings()


async def test_the_view_answers_a_page_of_rows_and_the_next_page_s_cursor(
    stores: dict[str, TeamKindStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_OWNERSHIP_VIEW_PAGE_SIZE", "1")
    reset_all_settings()

    page = await ops.list_team_things(owner=[MAKER], kind="gadgets")

    assert page.model_dump() == {
        "items": [{"name": "g-maker-private", "kind": "gadgets", "owner": MAKER, "enabled": True}],
        "next": {"kind": "gadgets", "name": "g-maker-private"},
    }


@pytest.mark.parametrize(("after_kind", "after_name"), [("gadgets", None), (None, "g-1")])
async def test_a_cursor_given_by_half_is_refused(
    stores: dict[str, TeamKindStore], after_kind: str | None, after_name: str | None
) -> None:
    with pytest.raises(BadRequestError, match=r"^after_kind and after_name are given together$"):
        await ops.list_team_things(after_kind=after_kind, after_name=after_name)


async def test_the_disable_and_the_enable_answer_the_record_s_row(stores: dict[str, TeamKindStore]) -> None:
    disabled = await ops.disable_team_thing(kind="gadgets", name="g-maker-private")
    enabled = await ops.enable_team_thing(kind="gadgets", name="g-maker-private")

    assert disabled.model_dump() == {"name": "g-maker-private", "kind": "gadgets", "owner": MAKER, "enabled": False}
    assert enabled.enabled is True
    assert stores["gadgets"].writes == [("g-maker-private", False), ("g-maker-private", True)]


async def test_the_caller_s_own_enabled_thing_is_out_of_the_acts_reach(stores: dict[str, TeamKindStore]) -> None:
    with pytest.raises(TeamThingOutOfReachError):
        await ops.disable_team_thing(kind="gadgets", name="g-own-enabled")


async def test_a_caller_that_is_no_administrator_is_refused_every_act(
    stores: dict[str, TeamKindStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _member() -> Caller:
        return _caller(is_admin=False)

    monkeypatch.setattr(ops, "resolve_caller", _member)

    with pytest.raises(ForbiddenError):
        await ops.list_team_things()
    with pytest.raises(ForbiddenError):
        await ops.disable_team_thing(kind="gadgets", name="g-maker-private")
    with pytest.raises(ForbiddenError):
        await ops.enable_team_thing(kind="gadgets", name="g-own-disabled")
    with pytest.raises(ForbiddenError):
        await ops.transfer_team_thing(kind="gadgets", name="g-maker-private")
    assert stores["gadgets"].writes == []
    assert stores["gadgets"].records["g-maker-private"].owner == MAKER


async def test_the_transfer_answers_the_record_as_it_left_it(
    stores: dict[str, TeamKindStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    at = datetime(2026, 12, 4, tzinfo=UTC)
    calls: list[tuple[str, str, str, str | None]] = []

    async def transfer(caller: str, kind: str, name: str, to: str | None) -> TransferredThing:
        calls.append((caller, kind, name, to))
        return TransferredThing(
            name=name, kind=kind, owner=ADMIN, enabled=True, transferred_by=caller, transferred_at=at
        )

    monkeypatch.setattr(ops, "_transfer_team_thing", transfer)

    moved = await ops.transfer_team_thing(kind="gadgets", name="g-maker-private")

    assert calls == [(ADMIN, "gadgets", "g-maker-private", None)]
    assert moved.model_dump() == {
        "name": "g-maker-private",
        "kind": "gadgets",
        "owner": ADMIN,
        "enabled": True,
        "transferred_by": ADMIN,
        "transferred_at": at,
    }
