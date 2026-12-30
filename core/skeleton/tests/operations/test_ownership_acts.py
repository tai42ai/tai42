"""The ownership acts the owned kinds' doors share: the create's and the edit's fields, the share and the unshare."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, ClassVar

import pytest
from pydantic import ValidationError
from tai42_contract.ownership import (
    KindNoun,
    OwnedKind,
    OwnedRecord,
    OwnershipLevel,
    OwnerUnboundError,
    UnknownShareeError,
)

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.ownership_acts import ShareRequest, kept_ownership, share_record, upserted_ownership
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.ownership import standing as standing_module

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import set_ownership_gate

pytestmark = pytest.mark.usefixtures("ownership_gate_off")

_TEAM = OwnedKind(level=OwnershipLevel.TEAM, key="boards", feature="boards", noun=KindNoun(one="board", many="boards"))
_PERSONAL = OwnedKind(
    level=OwnershipLevel.PERSONAL, key="notebooks", feature="notebooks", noun=KindNoun(one="notebook", many="notebooks")
)


class _Board(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = _TEAM


class _Notebook(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = _PERSONAL


def test_the_share_body_reads_with_as_a_list_or_everyone() -> None:
    assert ShareRequest.model_validate({"with": ["alice"]}).model_dump() == {"share_with": ["alice"]}
    assert ShareRequest.model_validate({"with": "*"}).share_with == "*"
    for body in ({"with": []}, {"with": "everyone"}, {}, {"with": "*", "owner": "alice"}):
        with pytest.raises(ValidationError):
            ShareRequest.model_validate(body)


def _reading[R: OwnedRecord](record: R | None) -> Callable[[], Awaitable[R | None]]:
    async def read() -> R | None:
        return record

    return read


async def _upserted(record: OwnedRecord | None) -> dict[str, Any]:
    async with upserted_ownership(_TEAM, "b1", read=_reading(record)) as fields:
        return fields


async def test_a_create_with_access_control_off_is_the_deployment_s_and_an_edit_keeps_the_fields() -> None:
    with bound_caller_identity("k-1", owner="alice"):
        created = await _upserted(None)
    assert created == {"owner": "deployment", "visibility": "private", "shared_with": None, "enabled": True}
    shared = _Board(owner="alice", visibility="shared", shared_with="*", enabled=False)
    with bound_caller_identity("deployment"):
        kept = await _upserted(shared)
    assert kept == kept_ownership(shared)
    assert set(kept) == {"owner", "visibility", "shared_with", "enabled", "transferred_by", "transferred_at"}


async def test_a_create_with_access_control_on_is_the_acting_principal_s_and_none_acting_is_unbound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(standing_module, "access_control_settings", lambda: AccessControlSettings(enable=True))
    every_owner_live(monkeypatch)
    with bound_caller_identity("k-1", owner="alice"):
        created = await _upserted(None)
    assert created["owner"] == "alice"
    with pytest.raises(
        OwnerUnboundError, match=r"^a record of kind board has no owner: the acting principal is unbound$"
    ):
        await _upserted(None)


async def test_share_and_unshare_write_the_sharing_through_the_store() -> None:
    written: list[_Board] = [_Board(owner="deployment")]

    async def _read() -> _Board:
        return written[-1]

    async def _write(record: _Board) -> None:
        written.append(record)

    shared = await share_record(_TEAM, "b1", ["alice", "bob"], read=_read, write=_write)
    assert (shared.name, shared.visibility, shared.shared_with) == ("b1", "shared", ["alice", "bob"])
    unshared = await share_record(_TEAM, "b1", None, read=_read, write=_write)
    assert (unshared.visibility, unshared.shared_with) == ("private", None)
    assert [record.visibility for record in written[1:]] == ["shared", "private"]


async def test_a_share_naming_a_principal_that_does_not_exist_is_refused_and_shares_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Principals:
        async def principal_policies(self, user_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
            return {user_id: {} for user_id in user_ids if user_id == "bob"}

    set_ownership_gate(monkeypatch, enable=True)
    every_owner_live(monkeypatch)
    monkeypatch.setattr(check_module, "access_control_store", _Principals)
    written: list[_Board] = []

    async def _read() -> _Board:
        return _Board(owner="alice")

    async def _write(record: _Board) -> None:
        written.append(record)

    with bound_caller_identity("alice"):
        with pytest.raises(UnknownShareeError, match=r"^principal bbo does not exist$") as caught:
            await share_record(_TEAM, "b1", ["bob", "bbo"], read=_read, write=_write)
        assert (caught.value.status, written) == (400, [])
        await share_record(_TEAM, "b1", ["bob"], read=_read, write=_write)
    assert [record.shared_with for record in written] == [["bob"]]


async def test_a_personal_kind_s_share_is_the_contract_s_400() -> None:
    async def _read() -> _Notebook:
        return _Notebook(owner="deployment")

    async def _write(_record: _Notebook) -> None:
        raise AssertionError("a refused share writes nothing")

    with pytest.raises(BadRequestError, match="notebook is personal and cannot be shared"):
        await share_record(_PERSONAL, "n1", "*", read=_read, write=_write)
