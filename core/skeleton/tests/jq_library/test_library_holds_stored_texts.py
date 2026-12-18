"""The stored jq library holds the stored texts its files read, as another template holds its include targets.

Access control on, the real use check. A write of a text a library file includes is judged by the library's build as
its writer renders it: content that breaks the library, or is not UTF-8 text, is refused naming the library, unless
the render meets a text out of the writer's reach, which is judged at use. A delete of a text a library file includes
is refused naming the library. The checked library write, the one writer of the library's own files, commits a
removed file another included. A storage restore row is judged against the library the same restore leaves.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import nullcontext
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplateEviction
from tai42_kit.utils.data.jq_library import JqLibraryProvider, bind_library_provider

import tai42_skeleton.operations.storage as storage_ops
from tai42_skeleton.app import instance
from tai42_skeleton.backup.registry import import_mode, restoring
from tai42_skeleton.backup.sections import _import_storage
from tai42_skeleton.jq_library.referees import JqLibraryRefereeRegistry
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.operations import holders as holders_module
from tai42_skeleton.operations.jq_library import put_jq_library_files
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.storage.ownership import StoredFileOwnership
from tai42_skeleton.template.errors import StoredObjectHeldError

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.recording_storage import RecordingStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership

pytestmark = pytest.mark.usefixtures("door_context")

_LIBRARY_FILE = "jq-library/files/base.jq"
_BREAKING = '"; garbage'
_HOLDS_MARK = "jq library 'jq-library' reads 'b/mark'"


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    """The app's store under the real use check and the stored library as the current one; the records answered."""
    with tai42_app.bound(instance.build_app()):
        staged = stage_gated_stored_files(monkeypatch)
        # The refusal's caller view reads the caller's readable tags as the use check does.
        monkeypatch.setattr(holders_module, "readable_feature_tags", check_module.readable_feature_tags)
        monkeypatch.setattr(instance.app._serving_core, "_jq_library_referee_registry", JqLibraryRefereeRegistry())
        replaced: JqLibraryProvider = bind_library_provider(instance.app._jq_library)
        try:
            yield staged
        finally:
            bind_library_provider(replaced)


def _provider() -> RecordingStorage:
    provider = instance.app.storage.provider
    assert isinstance(provider, RecordingStorage)
    return provider


def _text(resource_id: str) -> str:
    return _provider()._data(resource_id).decode("utf-8")


def _library_reading(body: str) -> None:
    """The library file ``base.jq`` defines ``x`` as the string ``body`` renders to; read again at its next use."""
    _provider().put(_LIBRARY_FILE, f'def x: "{body}";'.encode())
    instance.app._fire_template_evicted(TemplateEviction(path="jq-library", prefix=True))


async def test_a_write_of_a_text_a_library_file_includes_that_breaks_the_library_is_refused_naming_it(
    records: MemoryStoredFileOwnership,
) -> None:
    stage_stored_file(records, "b/mark", "loud", owner="b")
    _library_reading('{% include "b/mark" %}')

    with bound_caller_identity("b"):
        with pytest.raises(ConflictError) as refused:
            await storage_ops.upload_resource("b/mark", content_text=_BREAKING)
        assert _text("b/mark") == "loud"
        await storage_ops.upload_resource("b/mark", content_text="quiet")

    assert refused.value.status == 409
    assert f"{_HOLDS_MARK}; the new text fails there: jq library file '{_LIBRARY_FILE}'" in str(refused.value)
    assert _text("b/mark") == "quiet"


async def test_a_write_of_a_text_a_library_file_includes_that_is_not_utf8_text_is_refused_naming_the_library(
    records: MemoryStoredFileOwnership,
) -> None:
    stage_stored_file(records, "b/mark", "loud", owner="b")
    _library_reading('{% include "b/mark" %}')

    with bound_caller_identity("b"), pytest.raises(ConflictError) as refused:
        await storage_ops.upload_resource("b/mark", content_base64=base64.b64encode(b"\xff").decode())

    assert f"{_HOLDS_MARK}; the new text fails there: the new content is not UTF-8 text" in str(refused.value)
    assert _text("b/mark") == "loud"


async def test_a_write_whose_text_meets_through_a_library_file_a_text_out_of_its_writer_s_reach_lands(
    records: MemoryStoredFileOwnership,
) -> None:
    stage_stored_file(records, "b/mark", "loud", owner="b")
    stage_stored_file(records, "a/secret", "hidden", owner="a")
    _library_reading('{% include "b/mark" %}{% include "a/secret" %}')

    with bound_caller_identity("b"):
        await storage_ops.upload_resource("b/mark", content_text=_BREAKING)

    assert _text("b/mark") == _BREAKING


@pytest.mark.parametrize(
    "delete",
    [
        pytest.param(lambda manager: manager.delete_object("b/mark", standing=nullcontext()), id="delete_object"),
        pytest.param(lambda manager: manager.delete_objects(["b/mark"], standing=nullcontext()), id="delete_objects"),
        pytest.param(
            lambda manager: manager.delete_template_dir("b", ["b/mark", "b/other"], standing=nullcontext()),
            id="delete_template_dir",
        ),
    ],
)
async def test_a_delete_of_a_text_a_library_file_includes_is_refused_naming_the_library(
    records: MemoryStoredFileOwnership, delete: Any
) -> None:
    stage_stored_file(records, "b/mark", "loud", owner="b")
    stage_stored_file(records, "b/other", "free", owner="b")
    _library_reading('{% include "b/mark" %}')

    with bound_caller_identity("b"), pytest.raises(StoredObjectHeldError) as refused:
        await delete(tai42_app.storage.resource_manager)

    assert [holder.summary for holder in refused.value.holders] == [_HOLDS_MARK]
    assert [holder.kind for holder in refused.value.holders] == ["jq library"]
    assert set(_provider().objects) >= {"b/mark", "b/other"}


async def test_a_library_write_removing_a_file_another_includes_and_rewriting_that_one_commits(
    records: MemoryStoredFileOwnership,
) -> None:
    _provider().put("jq-library/files/part.jq", b"def p: 1;")
    _library_reading('{% include "jq-library/files/part.jq" %}')

    with bound_caller_identity("b"):
        await put_jq_library_files({"base.jq": "def x: 2;"})

    assert "jq-library/files/part.jq" not in _provider().objects
    assert _text(_LIBRARY_FILE) == "def x: 2;"


async def test_a_storage_restore_row_breaking_the_library_the_same_restore_leaves_is_refused(
    records: MemoryStoredFileOwnership,
) -> None:
    ownership = StoredFileOwnership(owner="b").model_dump(mode="json")
    rows = {
        "b/mark": {"content_text": _BREAKING, "content_type": None, "ownership": ownership},
        "b/other": {"content_text": "free", "content_type": None, "ownership": ownership},
    }
    library = {"version": 3, "files": {"files/base.jq": 'def x: "{% include "b/mark" %}";'}}

    with (
        bound_caller_identity("root", is_admin=True),
        import_mode("overwrite"),
        restoring({"storage": rows, "jq_library": library}),
    ):
        report = await _import_storage(rows)

    assert len(report.errors) == 1
    assert "b/mark" in report.errors[0]
    assert _HOLDS_MARK in report.errors[0]
    assert "b/mark" not in _provider().objects
    assert _text("b/other") == "free"
