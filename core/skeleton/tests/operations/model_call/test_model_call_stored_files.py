"""A stored file handed to a model call, read through the storage's one check: the caller's is the model's block, and
one the check does not let the caller read ends the call with the check's own text, nothing written."""

from __future__ import annotations

import base64

import pytest
from langchain_core.messages import HumanMessage
from tai42_contract.ownership import RecordOutOfReachError

from tai42_skeleton.app import instance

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
