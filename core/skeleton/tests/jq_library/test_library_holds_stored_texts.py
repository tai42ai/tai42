"""The stored jq library holds the stored texts its files read, as another template holds its include targets.

Access control on, the real use check. A write of a text a library file includes is judged by the library's build as
its writer renders it: content that breaks the library, or is not UTF-8 text, is refused naming the library, unless
the render meets a text out of the writer's reach, which is judged at use. A delete of a text a library file includes
is refused naming the library. The checked library write, the one writer of the library's own files, commits a
removed file another included. A storage restore row is judged against the library the same restore leaves; where
that library refuses, the restore leaves the held one, which judges the row, and the library restore reports its
refusal. A read of the held texts that is refused, and a store fault, raise as themselves. One write or delete lists
and reads the library's files once, and one delete walks their includes once.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator, Mapping
from contextlib import nullcontext
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplateEviction
from tai42_kit.settings import NotConfiguredError
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import JqLibraryProvider, bind_library_provider

import tai42_skeleton.operations.storage as storage_ops
from tai42_skeleton.app import instance
from tai42_skeleton.backup.jq_library_section import import_jq_library
from tai42_skeleton.backup.registry import import_mode, restoring
from tai42_skeleton.backup.storage_section import _import_storage
from tai42_skeleton.jq_library.referees import JqLibraryRefereeRegistry
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.operations import holders as holders_module
from tai42_skeleton.operations.jq_library import put_jq_library_files
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.routers import storage as storage_router
from tai42_skeleton.storage.ownership import StoredFileOwnership
from tai42_skeleton.template.errors import StoredObjectHeldError

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .._http_requests import http_request, path_params_request
from .._http_responses import response_json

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


def _provider() -> InMemoryBytesStorage:
    provider = instance.app.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    return provider


def _text(resource_id: str) -> str:
    return _provider().stored(resource_id).decode("utf-8")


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
    assert set(_provider().items) >= {"b/mark", "b/other"}


async def test_a_library_write_removing_a_file_another_includes_and_rewriting_that_one_commits(
    records: MemoryStoredFileOwnership,
) -> None:
    _provider().put("jq-library/files/part.jq", b"def p: 1;")
    _library_reading('{% include "jq-library/files/part.jq" %}')

    with bound_caller_identity("b"):
        await put_jq_library_files({"base.jq": "def x: 2;"})

    assert "jq-library/files/part.jq" not in _provider().items
    assert _text(_LIBRARY_FILE) == "def x: 2;"


async def test_a_storage_restore_row_breaking_the_library_the_same_restore_makes_lands_and_that_library_is_refused(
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
        library_report = await import_jq_library(library)

    assert report.errors == []
    assert _text("b/mark") == _BREAKING
    assert _text("b/other") == "free"
    assert len(library_report.errors) == 1
    assert f"jq library file '{_LIBRARY_FILE}'" in library_report.errors[0]
    assert _LIBRARY_FILE not in _provider().items


_UNSET = "storage is not configured: set STORAGE_ROOT."


def _library_listing_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider's listing of the library's directory raises the provider's ``NotConfiguredError``."""
    provider = _provider()
    listed = provider.list

    async def list_(directory: str | None = None) -> list[str]:
        if directory == "jq-library":
            raise NotConfiguredError(_UNSET)
        return await listed(directory)

    monkeypatch.setattr(provider, "list", list_)


@pytest.mark.parametrize(
    "door",
    [
        pytest.param(
            lambda: storage_router.upload_resource(
                http_request(
                    "POST",
                    "/api/storage/resources",
                    body=json.dumps({"id": "b/mark", "content_text": "quiet"}).encode(),
                    after_body="disconnect",
                )
            ),
            id="upload",
        ),
        pytest.param(lambda: storage_router.delete_resource(path_params_request(resource_id="b/mark")), id="delete"),
    ],
)
async def test_a_write_or_delete_whose_library_listing_is_unconfigured_is_501_naming_the_variable(
    records: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch, door: Any
) -> None:
    stage_stored_file(records, "b/mark", "loud", owner="b")
    _library_reading('{% include "b/mark" %}')
    _library_listing_unconfigured(monkeypatch)

    with bound_caller_identity("b"):
        resp = await door()

    assert (resp.status_code, response_json(resp)) == (501, {"error": _UNSET})
    assert _text("b/mark") == "loud"


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(lambda manager: manager.upload_template("b/mark", "quiet"), id="upload"),
        pytest.param(lambda manager: manager.delete_object("b/mark", standing=nullcontext()), id="delete"),
    ],
)
async def test_a_library_file_that_is_not_utf8_text_raises_from_a_write_or_delete_and_holds_nothing(
    records: MemoryStoredFileOwnership, write: Any
) -> None:
    stage_stored_file(records, "b/mark", "loud", owner="b")
    _provider().put("jq-library/files/binary.jq", b"\xff")
    _library_reading('{% include "b/mark" %}')

    with (
        bound_caller_identity("b"),
        pytest.raises(JqLibraryError, match=r"^jq library file 'jq-library/files/binary\.jq' is not UTF-8 text$"),
    ):
        await write(tai42_app.storage.resource_manager)

    assert _text("b/mark") == "loud"


async def test_a_write_judged_by_the_library_lists_and_reads_its_files_once(records: MemoryStoredFileOwnership) -> None:
    stage_stored_file(records, "b/mark", "loud", owner="b")
    _provider().put("jq-library/files/other.jq", b"def y: 1;")
    _library_reading('{% include "b/mark" %}')
    _provider().calls.clear()

    with bound_caller_identity("b"):
        await storage_ops.upload_resource("b/mark", content_text="quiet")

    calls = _provider().calls
    assert calls.count(("list", "jq-library")) == 1
    assert [calls.count(("load", file_id)) for file_id in (_LIBRARY_FILE, "jq-library/files/other.jq")] == [1, 1]


async def test_a_delete_lists_the_library_s_place_once_and_reads_each_library_file_once(
    records: MemoryStoredFileOwnership,
) -> None:
    stage_stored_file(records, "b/mark", "loud", owner="b")
    stage_stored_file(records, "b/loose", "free", owner="b")
    _provider().put("jq-library/files/other.jq", b"def y: 1;")
    _library_reading('{% include "b/mark" %}')
    _provider().calls.clear()

    with bound_caller_identity("b"):
        await tai42_app.storage.resource_manager.delete_object("b/loose", standing=nullcontext())

    calls = _provider().calls
    assert "b/loose" not in _provider().items
    assert calls.count(("list", "jq-library")) == 1
    assert [calls.count(("load", file_id)) for file_id in (_LIBRARY_FILE, "jq-library/files/other.jq")] == [1, 1]


async def test_a_directory_delete_walks_the_library_s_includes_once(
    records: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("mark", "other", "third"):
        stage_stored_file(records, f"b/{name}", name, owner="b")
    _library_reading('{% include "b/mark" %}')
    manager = tai42_app.storage.resource_manager
    walked: list[frozenset[str]] = []
    reached_from = manager.reached_from

    async def counted(roots: Mapping[str, str]) -> frozenset[str]:
        walked.append(frozenset(roots))
        return await reached_from(roots)

    monkeypatch.setattr(manager, "reached_from", counted)
    with bound_caller_identity("b"), pytest.raises(StoredObjectHeldError) as refused:
        await manager.delete_template_dir("b", ["b/mark", "b/other", "b/third"], standing=nullcontext())

    assert [holder.summary for holder in refused.value.holders] == [_HOLDS_MARK]
    assert walked == [frozenset({_LIBRARY_FILE})]


async def test_a_store_fault_reading_a_text_on_the_library_s_include_walk_raises_from_a_delete_and_deletes_nothing(
    records: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage_stored_file(records, "b/mark", '{% include "b/deep" %}', owner="b")
    stage_stored_file(records, "b/deep", "deep", owner="b")
    _library_reading('{% include "b/mark" %}')
    provider = _provider()
    loaded = provider.load

    async def load(path: str) -> str:
        if path == "b/mark":
            raise OSError("b/mark unreachable")
        return await loaded(path)

    monkeypatch.setattr(provider, "load", load)
    with bound_caller_identity("b"), pytest.raises(OSError, match=r"^b/mark unreachable$"):
        await tai42_app.storage.resource_manager.delete_object("b/deep", standing=nullcontext())

    assert _text("b/deep") == "deep"
