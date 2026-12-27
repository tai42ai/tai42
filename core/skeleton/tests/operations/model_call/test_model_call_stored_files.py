"""A stored file handed to a model call, read through the storage's one check: the caller's is the model's block, and
one the check does not let the caller read ends the call with the check's own text, nothing written; in a line it is
named in the line's text with that text."""

from __future__ import annotations

import base64
from collections.abc import Collection

import pytest
from langchain_core.messages import HumanMessage
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.storage import StoredObject

from tai42_skeleton.app import instance
from tai42_skeleton.operations.errors import OperationFailedError

from ..._fakes.memory_storage import InMemoryBytesStorage
from ..._fakes.scripted_chat import answer
from ..._fakes.stored_file_ownership import stage_another_makers_private_file
from ._rig import DURABLE, RigStores, bind_rig_stores

pytestmark = pytest.mark.usefixtures("process_app_bound")

_FILE = "pictures/cat.png"
_PICTURE = b"\x89PNG stored picture"


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> RigStores:
    """The model call's stores, beside a private stored picture of ``alice``'s."""
    files = InMemoryBytesStorage()
    files.put(_FILE, _PICTURE, "image/png")
    monkeypatch.setattr(instance.app._storage_registry, "_provider", files)
    stage_another_makers_private_file(monkeypatch, _FILE, maker="alice")
    bound = RigStores()
    bind_rig_stores(monkeypatch, bound)
    return bound


async def test_a_stored_file_of_the_callers_reaches_the_model(stores: RigStores) -> None:
    model = stores.script(answer("a cat"))
    await stores.call(principal="alice", input={"text": "what is it?", "attachments": [{"file": _FILE}]})
    [asked] = [message for message in model.sent[0] if isinstance(message, HumanMessage)]
    [image] = [block for block in asked.content if isinstance(block, dict) and block["type"] == "image"]
    assert (image["base64"], image["mime_type"]) == (base64.b64encode(_PICTURE).decode("ascii"), "image/png")


@pytest.mark.parametrize("resource_id", [_FILE, "pictures/none.png"], ids=["another principal's", "none"])
async def test_a_stored_file_out_of_the_callers_reach_is_refused_with_the_checks_text(
    stores: RigStores, resource_id: str
) -> None:
    model = stores.script()
    with pytest.raises(RecordOutOfReachError) as refused:
        await stores.call(
            principal="bob",
            input={"text": "what is it?", "attachments": [{"file": resource_id}]},
            thread="t",
            checkpoint_provider=DURABLE,
        )
    assert (refused.value.status, refused.value.message) == (404, f"file {resource_id} is not yours or does not exist")
    assert model.sent == []
    assert all(not list(saver.list(None)) for saver in stores.savers.values())


async def test_a_line_s_stored_file_out_of_the_callers_reach_is_named_in_its_text(stores: RigStores) -> None:
    model = stores.script(answer("went on"))
    line = {"role": "user", "content": "the cat", "attachments": [{"file": _FILE}]}

    await stores.call(principal="bob", input={"text": "and?", "unseen": [line]}, thread="t")

    handed = model.sent[0][-2]
    assert handed.text == f"the cat\nAttached file: {_FILE} (file {_FILE} is not yours or does not exist)"


@pytest.fixture
def disabled_for_bob(monkeypatch: pytest.MonkeyPatch, stores: RigStores) -> None:
    """The picture shared by ``alice`` with ``bob``, whose role reads files, and disabled."""
    records = stage_another_makers_private_file(monkeypatch, _FILE, maker="alice")
    records.own(_FILE, "alice", visibility="shared", shared_with=["bob"], enabled=False)

    async def _every_tag(tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags)

    monkeypatch.setattr("tai42_skeleton.ownership.check.readable_feature_tags", _every_tag)


@pytest.mark.usefixtures("disabled_for_bob")
async def test_a_line_s_shared_file_that_is_disabled_is_named_in_its_text(
    stores: RigStores, caplog: pytest.LogCaptureFixture
) -> None:
    model = stores.script(answer("went on"))
    line = {"role": "user", "content": "the cat", "attachments": [{"file": _FILE}]}

    await stores.call(principal="bob", input={"text": "and?", "unseen": [line]}, thread="t")

    [sent] = model.sent
    assert sent[-2].content == [
        {"type": "text", "text": f"the cat\nAttached file: {_FILE} (file {_FILE} is disabled)"},
    ]
    [warning] = [record for record in caplog.records if "is not handed" in record.message]
    assert warning.message == f"line 0 attachment {_FILE} is not handed: file {_FILE} is disabled"


@pytest.mark.usefixtures("disabled_for_bob")
async def test_a_shared_file_that_is_disabled_is_refused_as_the_calls_own_attachment(stores: RigStores) -> None:
    model = stores.script()
    with pytest.raises(RecordDisabledError) as refused:
        await stores.call(
            principal="bob",
            input={"text": "what is it?", "attachments": [{"file": _FILE}]},
            thread="t",
            checkpoint_provider=DURABLE,
        )
    assert (refused.value.status, refused.value.message) == (409, f"file {_FILE} is disabled")
    assert model.sent == []
    assert all(not list(saver.list(None)) for saver in stores.savers.values())


async def test_a_line_s_stored_file_the_platform_fails_to_read_fails_the_call(
    stores: RigStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fails(self: InMemoryBytesStorage, path: str) -> StoredObject:
        raise OperationFailedError("the storage does not answer")

    monkeypatch.setattr(InMemoryBytesStorage, "load_object", _fails)
    model = stores.script()
    line = {"role": "user", "content": "the cat", "attachments": [{"file": _FILE}]}
    with pytest.raises(OperationFailedError, match="the storage does not answer"):
        await stores.call(principal="alice", input={"text": "and?", "unseen": [line]}, thread="t")
    assert model.sent == []
