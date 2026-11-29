"""The ownership acts the owned kinds' doors share: the create's and the edit's fields, the share and the unshare."""

from __future__ import annotations

from typing import ClassVar

import pytest
from pydantic import ValidationError
from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel, OwnerUnboundError

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.ownership_acts import ShareRequest, kept_ownership, share_record, write_ownership
from tai42_skeleton.ownership import standing as standing_module

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate

_TEAM = OwnedKind(level=OwnershipLevel.TEAM, key="boards", noun=KindNoun(one="board", many="boards"))
_PERSONAL = OwnedKind(level=OwnershipLevel.PERSONAL, key="notebooks", noun=KindNoun(one="notebook", many="notebooks"))


class _Board(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = _TEAM


class _Notebook(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = _PERSONAL


@pytest.fixture(autouse=True)
def _ownership_gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    set_ownership_gate(monkeypatch, enable=False)


def test_the_share_body_reads_with_as_a_list_or_everyone() -> None:
    assert ShareRequest.model_validate({"with": ["alice"]}).model_dump() == {"share_with": ["alice"]}
    assert ShareRequest.model_validate({"with": "*"}).share_with == "*"
    for body in ({"with": []}, {"with": "everyone"}, {}, {"with": "*", "owner": "alice"}):
        with pytest.raises(ValidationError):
            ShareRequest.model_validate(body)


async def test_a_create_with_access_control_off_is_the_deployment_s_and_an_edit_keeps_the_fields() -> None:
    with bound_caller_identity("k-1", owner="alice"):
        created = await write_ownership(None, _TEAM, name="b1", feature="boards")
    assert created == {"owner": "deployment", "visibility": "private", "shared_with": None, "enabled": True}
    shared = _Board(owner="alice", visibility="shared", shared_with="*", enabled=False)
    with bound_caller_identity("deployment"):
        kept = await write_ownership(shared, _TEAM, name="b1", feature="boards")
    assert kept == kept_ownership(shared)
    assert set(kept) == {"owner", "visibility", "shared_with", "enabled", "transferred_by", "transferred_at"}


async def test_a_create_with_access_control_on_is_the_acting_principal_s_and_none_acting_is_unbound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(standing_module, "access_control_settings", lambda: AccessControlSettings(enable=True))
    with bound_caller_identity("k-1", owner="alice"):
        created = await write_ownership(None, _TEAM, name="b1", feature="boards")
    assert created["owner"] == "alice"
    with pytest.raises(
        OwnerUnboundError, match=r"^a record of kind board has no owner: the acting principal is unbound$"
    ):
        await write_ownership(None, _TEAM, name="b1", feature="boards")


async def test_share_and_unshare_write_the_sharing_through_the_store() -> None:
    written: list[_Board] = []

    async def _write(record: _Board) -> None:
        written.append(record)

    board = _Board(owner="deployment")
    shared = await share_record(board, ["alice", "bob"], name="b1", feature="boards", write=_write)
    assert (shared.name, shared.visibility, shared.shared_with) == ("b1", "shared", ["alice", "bob"])
    unshared = await share_record(written[-1], None, name="b1", feature="boards", write=_write)
    assert (unshared.visibility, unshared.shared_with) == ("private", None)
    assert [record.visibility for record in written] == ["shared", "private"]


async def test_a_personal_kind_s_share_is_the_contract_s_400() -> None:
    async def _write(_record: _Notebook) -> None:
        raise AssertionError("a refused share writes nothing")

    with pytest.raises(BadRequestError, match="notebook is personal and cannot be shared"):
        await share_record(_Notebook(owner="deployment"), "*", name="n1", feature="notebooks", write=_write)
