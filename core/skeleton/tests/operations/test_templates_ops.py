"""Op-level oracles for the templates operations.

``upload_template`` takes a ``path`` argument and returns ``{"path", "uploaded", "fanout"}``;
the traversal guard raises the typed ``BadRequestError`` (the route's ``400``). The
other ops are pinned directly (the route oracles pin the same behavior through the
adapter). Projection carries ``destructiveHint`` for the mutating ops.

The compiled template is held in a per-worker cache, so every write op writes the store,
then broadcasts an ``evict_template`` op (``clear_templates_cache`` broadcasts
``clear_template_cache``) on the worker bus so the whole fleet drops the stale
compilation; the response embeds the per-worker fleet report. These oracles pin that
broadcast (op shape + self-entry payload) against the recording :class:`FakeBus`.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from tai42_contract.errors import OperationError
from tai42_contract.manifest import ApiToolsConfig
from tai42_contract.template import TemplatedText, TemplateEviction, TemplateNotFoundError
from tests._fakes.served_routes import routes_serving_every_operation_of

import tai42_skeleton.operations.templates as templates_ops
from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.models import LocalApplyResult, OpOutcome
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.operations._broadcast import FleetBroadcastError
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
)
from tai42_skeleton.operations.projection import project_operations
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.operations.response_models.templates import TemplateTextEntry
from tai42_skeleton.operations.templates import (
    clear_templates_cache,
    delete_template,
    delete_template_dir,
    get_template,
    list_templates,
    render_template,
    upload_template,
)
from tai42_skeleton.storage.ownership import stored_ids_starting_with
from tai42_skeleton.template import (
    HolderUnreadableError,
    NoStorageProviderError,
    PartialDirectoryDeleteError,
    ResourceManager,
)

from .._fakes.bus import FakeBus, fork_child_bus
from .._fakes.content_fixtures import (
    FILES_INSTALL_LINE,
    LOCKED_PDF_MESSAGE,
    NOTES_PDF,
    RAGGED_CSV,
    locked_pdf,
    png,
)
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.owner_share import record_held_checks, record_share_and_publish
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.partial_delete_storage import PartialDeleteStorage
from .._fakes.projected_tools import ProjectedToolsRecorder, projected_operation_tools
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_file_ownership import (
    MemoryStoredFileOwnership,
    StoredFilesStorage,
    install_stored_file_ownership,
    records_of,
)
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import (
    HELD_DIRECTORY_REFUSAL,
    HELD_HOLDERS,
    HELD_TEMPLATE_REFUSAL,
    STORE_UNAVAILABLE_FAULT,
    STORED_PRESET_FAULT,
    app_held_templates,
    fresh_referees,
    hold_jq_gate,
    hook_referee,
    store_unavailable_referee,
    stored_preset_fault_referee,
    value_error_referee,
)
from .._fakes.template_store import RecordingTemplateStore


def _install(
    monkeypatch: pytest.MonkeyPatch, tm: RecordingTemplateStore | ResourceManager, bus: FakeBus | None = None
) -> FakeBus:
    """Point the op module's ``tai42_app`` at ``tm`` and install a recording bus so the
    fleet ``evict_template`` / ``clear_template_cache`` broadcast is assertable."""
    fake_app = SimpleNamespace(storage=SimpleNamespace(resource_manager=tm))
    monkeypatch.setattr(templates_ops, "tai42_app", fake_app)
    bus = bus or FakeBus()
    monkeypatch.setattr(instance.app, "_bus", bus)
    return bus


@pytest.fixture(autouse=True)
def files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    """The stored files' records in memory, access control off, a provider registered: each test stages its own."""
    monkeypatch.setattr(instance.app._storage_registry, "_provider", InMemoryBytesStorage())
    set_ownership_gate(monkeypatch, enable=False)
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> RecordingTemplateStore:
    tm = RecordingTemplateStore()
    _install(monkeypatch, tm)
    return tm


# -- upload_template --


async def test_upload_template_delegates_and_returns_path_uploaded(manager: RecordingTemplateStore) -> None:
    # Arg ``path``; returns ``{"path", "uploaded", "fanout"}``.
    result = await upload_template("greeting.j2", "Hi {{ name }}")

    assert result["path"] == "greeting.j2"
    assert result["uploaded"] is True
    assert result["fanout"]["mode"] == "local-only"  # no sibling bus configured
    assert manager.uploaded == {"greeting.j2": "Hi {{ name }}"}


async def test_upload_template_writes_store_then_broadcasts_evict(monkeypatch: pytest.MonkeyPatch) -> None:
    # The store write is this worker's local apply, and the op broadcasts an untargeted
    # ``evict_template`` carrying the key so every sibling drops its stale compilation.
    # Removing the broadcast (writing the store directly) leaves this unasserted — the
    # exact per-worker liveness bug this op closes.
    tm = RecordingTemplateStore()
    bus = _install(monkeypatch, tm, FakeBus(remotes=["serve-w1"]))

    result = await upload_template("greeting.j2", "Hi {{ name }}")

    assert tm.uploaded == {"greeting.j2": "Hi {{ name }}"}
    assert bus.publish_calls == [
        (
            {"op": "evict_template", "path": "greeting.j2"},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload=None),
        )
    ]
    # The response embeds the per-worker fleet report so a caller has deterministic proof
    # the eviction propagated.
    assert result["fanout"]["mode"] == "fleet"
    assert {r["name"]: r["outcome"] for r in result["fanout"]["results"]} == {
        "serve-test": "applied",
        "serve-w1": "applied",
    }


@pytest.mark.parametrize("bad", ["/abs.j2", "../escape.j2", "a/../../etc", "back\\slash"])
async def test_upload_template_rejects_traversal_path(manager: RecordingTemplateStore, bad: str) -> None:
    # A traversal path raises the route's typed ``BadRequestError`` (400) — never
    # reaching the store.
    with pytest.raises(BadRequestError):
        await upload_template(bad, "content")
    assert manager.uploaded == {}


async def test_upload_template_of_a_key_the_provider_refuses_is_bad_request_writing_nothing(
    manager: RecordingTemplateStore, files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(path: str) -> None:
        raise ValueError(f"key {path} is kept by the store")

    monkeypatch.setattr(instance.app._storage_registry._provider, "stat", refuse)
    with pytest.raises(BadRequestError) as caught:
        await upload_template("kept/x", "content")
    assert caught.value.message == "key kept/x is kept by the store"
    assert manager.uploaded == {}
    assert files.records == {}


async def test_upload_template_rejects_non_string_content(manager: RecordingTemplateStore) -> None:
    with pytest.raises(BadRequestError, match="content must be a string"):
        await upload_template("ok.j2", 123)  # pyright: ignore[reportArgumentType] - the number a body can hold is what the upload refuses as a template
    assert manager.uploaded == {}


# -- get / delete / render / list / clear characterization ---------------------


@pytest.fixture
def entry_store(monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership) -> StoredFilesStorage:
    """A recording provider behind the real resource manager, read by ``get_template``; each object it stages is a
    stored file."""
    provider = StoredFilesStorage(files)
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    tm = ResourceManager(
        provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
        stored_ids_starting_with=stored_ids_starting_with,
    )
    monkeypatch.setattr(templates_ops, "tai42_app", SimpleNamespace(storage=SimpleNamespace(resource_manager=tm)))
    return provider


_ANY_SCALAR = [{"type": "boolean"}, {"type": "null"}, {"type": "number"}, {"type": "string"}]


async def test_get_template_text_entry_carries_the_inferred_schema(entry_store: StoredFilesStorage) -> None:
    entry_store.stage_stored_file("greet.j2", b"Hello {{ name }}", "text/plain")
    assert await get_template("greet.j2") == {
        "kind": "text",
        "id": "greet.j2",
        "content_type": "text/plain",
        "size": 16,
        "content": "Hello {{ name }}",
        "schema": {
            "type": "object",
            "properties": {"name": {"title": "name", "anyOf": _ANY_SCALAR}},
            "required": ["name"],
        },
        "schema_error": None,
    }


async def test_get_template_infers_the_schema_of_a_page_from_its_markup(entry_store: StoredFilesStorage) -> None:
    page = (
        b"<!DOCTYPE html><html><head><title>Notes</title></head><body><h1>Notes</h1>"
        + b"<p>Plain <b>page</b> of notes.</p>" * 40
        + b'<p>Read <a href="{{ link }}">the page</a>.</p></body></html>\n'
    )
    entry_store.stage_stored_file("pages/a.html", page, "text/html")
    entry = await get_template("pages/a.html")
    assert entry["content"] == page.decode()
    assert list(entry["schema"]["properties"]) == ["link"]


async def test_get_template_serves_a_csv_with_uneven_rows_as_its_text(entry_store: StoredFilesStorage) -> None:
    entry_store.stage_stored_file("data/scores.csv", RAGGED_CSV)
    entry = await get_template("data/scores.csv")
    assert (entry["kind"], entry["content"]) == ("text", RAGGED_CSV.decode())


async def test_get_template_marks_a_schema_the_inference_cannot_type(entry_store: StoredFilesStorage) -> None:
    entry_store.stage_stored_file("d.j2", b"{{ {'a': 1} }}{{ who }}")
    entry = await get_template("d.j2")
    assert entry["schema"]["x-tai42-inference"] == "partial"
    assert entry["schema_error"] is None


async def test_get_template_serves_broken_jinja_with_the_schema_error(entry_store: StoredFilesStorage) -> None:
    entry_store.stage_stored_file("broken.j2", b"Hello {{ name }")
    entry = await get_template("broken.j2")
    assert entry["content"] == "Hello {{ name }"
    assert entry["schema"] is None
    assert entry["schema_error"] == "template error: unexpected '}'"


async def test_get_template_document_entry_has_a_null_schema_and_no_error(entry_store: StoredFilesStorage) -> None:
    entry_store.stage_stored_file("docs/notes.pdf", NOTES_PDF, "application/pdf")
    entry = await get_template("docs/notes.pdf")
    assert entry["kind"] == "document"
    assert "Quarterly notes" in entry["content"]
    assert entry["schema"] is None
    assert "schema_error" not in entry


async def test_get_template_binary_entry_has_a_null_schema(entry_store: StoredFilesStorage) -> None:
    image = png()
    entry_store.stage_stored_file("img/a.png", image, "image/png")
    assert await get_template("img/a.png") == {
        "kind": "binary",
        "id": "img/a.png",
        "content_type": "image/png",
        "size": len(image),
        "schema": None,
    }


async def test_get_template_empty_id_is_field_specific_400(entry_store: StoredFilesStorage) -> None:
    # A blank id is a field-specific 400 naming ``template_id`` (ahead of the key
    # guard, whose message names the key).
    with pytest.raises(BadRequestError, match="template_id must be a non-empty string"):
        await get_template("")


async def test_get_template_of_a_stored_file_whose_object_is_missing_is_not_found(
    entry_store: StoredFilesStorage,
) -> None:
    entry_store.records.own("gone.j2")
    with pytest.raises(NotFoundError, match=r"^resource 'gone\.j2' not found$"):
        await get_template("gone.j2")


@pytest.mark.parametrize("key", ["a//b", "../x"])
async def test_get_template_refuses_a_non_canonical_key(entry_store: StoredFilesStorage, key: str) -> None:
    with pytest.raises(BadRequestError) as caught:
        await get_template(key)
    assert caught.value.message == _non_canonical(key)
    assert entry_store.calls == []


async def test_get_template_without_a_provider_is_the_501(entry_store: StoredFilesStorage, monkeypatch) -> None:
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    with pytest.raises(NoStorageProviderError):
        await get_template("a.j2")


async def test_get_template_refuses_an_extractors_failure_with_its_text(entry_store: StoredFilesStorage) -> None:
    entry_store.stage_stored_file("docs/locked.pdf", locked_pdf())
    with pytest.raises(BadRequestError) as locked:
        await get_template("docs/locked.pdf")
    assert locked.value.message == f"resource 'docs/locked.pdf' cannot be loaded: {LOCKED_PDF_MESSAGE}"


@pytest.mark.usefixtures("files_extra_missing")
async def test_get_template_without_the_files_extra_is_the_501(entry_store: StoredFilesStorage) -> None:
    entry_store.stage_stored_file("greet.j2", b"Hello {{ name }}")
    with pytest.raises(NotSupportedError) as caught:
        await get_template("greet.j2")
    assert caught.value.message == FILES_INSTALL_LINE


def test_a_template_text_entry_carries_exactly_one_of_schema_and_schema_error() -> None:
    base = {"kind": "text", "id": "a", "content_type": None, "size": 1, "content": "x"}
    TemplateTextEntry.model_validate({**base, "schema": {}, "schema_error": None})
    TemplateTextEntry.model_validate({**base, "schema": None, "schema_error": "template error: x"})
    with pytest.raises(ValidationError, match="exactly one"):
        TemplateTextEntry.model_validate({**base, "schema": {}, "schema_error": "template error: x"})
    with pytest.raises(ValidationError, match="exactly one"):
        TemplateTextEntry.model_validate({**base, "schema": None, "schema_error": None})


async def test_delete_template_delegates(manager: RecordingTemplateStore, files: MemoryStoredFileOwnership) -> None:
    files.own("x.j2")
    result = await delete_template("x.j2")
    assert result["path"] == "x.j2"
    assert result["deleted"] is True
    assert result["fanout"]["mode"] == "local-only"
    assert manager.deleted == ["x.j2"]


async def test_delete_template_broadcasts_evict(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    files.own("x.j2")
    tm = RecordingTemplateStore()
    bus = _install(monkeypatch, tm, FakeBus(remotes=["serve-w1"]))

    result = await delete_template("x.j2")

    assert tm.deleted == ["x.j2"]
    assert bus.publish_calls == [
        (
            {"op": "evict_template", "path": "x.j2"},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload=None),
        )
    ]
    assert result["fanout"]["mode"] == "fleet"


@pytest.mark.parametrize("bad", ["/abs.j2", "../escape.j2", "back\\slash"])
async def test_delete_template_rejects_traversal(manager: RecordingTemplateStore, bad: str) -> None:
    with pytest.raises(BadRequestError):
        await delete_template(bad)
    assert manager.deleted == []


async def test_delete_template_dir_delegates(manager: RecordingTemplateStore, files: MemoryStoredFileOwnership) -> None:
    files.own("prompts/archive/a.j2")
    result = await delete_template_dir("prompts/archive")
    assert result["path"] == "prompts/archive"
    assert result["deleted"] is True
    assert result["fanout"]["mode"] == "local-only"
    assert manager.deleted == ["prompts/archive"]
    assert files.records == {}


async def test_delete_template_dir_broadcasts_evict_prefix(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    # A dir delete broadcasts ``evict_template`` with ``prefix`` set, so a receiving
    # worker evicts every compilation under the directory key rather than one exact key.
    files.own("prompts/archive/a.j2")
    tm = RecordingTemplateStore()
    bus = _install(monkeypatch, tm, FakeBus(remotes=["serve-w1"]))

    result = await delete_template_dir("prompts/archive")

    assert tm.deleted == ["prompts/archive"]
    assert bus.publish_calls == [
        (
            {"op": "evict_template", "path": "prompts/archive", "prefix": True},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload=None),
        )
    ]
    assert result["fanout"]["mode"] == "fleet"


@pytest.mark.parametrize("bad", ["/abs", "../escape", "a/../../etc", "back\\slash"])
async def test_delete_template_dir_rejects_traversal(manager: RecordingTemplateStore, bad: str) -> None:
    with pytest.raises(BadRequestError):
        await delete_template_dir(bad)
    assert manager.deleted == []


async def test_delete_template_dir_holding_no_stored_file_is_not_found(manager: RecordingTemplateStore) -> None:
    # A directory holding none of the caller's stored files is a loud 404, never a no-op.
    with pytest.raises(NotFoundError, match=r"^directory 'prompts/gone' holds no file of yours or does not exist$"):
        await delete_template_dir("prompts/gone")
    assert manager.deleted == []


_NON_CANONICAL = ["./a", "a/../b", "a//b", "a/", "/a", ".", "a/..", "x/.", "../x"]


def _non_canonical(key: str) -> str:
    return f"non-canonical store key {key!r}: a key is '/'-separated names with no empty, '.' or '..' segment"


@pytest.mark.parametrize("key", _NON_CANONICAL)
async def test_every_template_door_refuses_a_non_canonical_key(manager: RecordingTemplateStore, key: str) -> None:
    for call in (
        lambda: upload_template(key, "content"),
        lambda: delete_template(key),
        lambda: delete_template_dir(key),
        lambda: render_template(TemplatedText(id=key)),
    ):
        with pytest.raises(BadRequestError) as caught:
            await call()
        assert caught.value.message == _non_canonical(key)
    assert manager.uploaded == {}
    assert manager.deleted == []


async def test_delete_template_dir_store_value_error_is_bad_request(
    manager: RecordingTemplateStore, monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    # The manager's directory delete refuses the root as ``ValueError`` before the provider
    # is called; that refusal is the door's 400, never a 500.
    files.own("prompts/archive/a.j2")

    async def _boundary(path: str, ids: list[str], *, standing: AbstractAsyncContextManager[object]) -> None:
        raise ValueError("Refusing to delete the storage root or above it; a directory path is required.")

    monkeypatch.setattr(manager, "delete_template_dir", _boundary)
    with pytest.raises(BadRequestError, match="storage root"):
        await delete_template_dir("prompts/archive")


async def test_delete_template_dir_infra_error_propagates(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    # A genuine infra failure is neither a 404 nor a 400: it propagates as it is (a 500),
    # never masked as a client error, and a failure the store does not mark as begun
    # publishes nothing.
    files.own("prompts/archive/a.j2")
    tm = RecordingTemplateStore()
    bus = _install(monkeypatch, tm)

    async def _boom(path: str, ids: list[str], *, standing: AbstractAsyncContextManager[object]) -> None:
        raise RuntimeError("storage down")

    monkeypatch.setattr(tm, "delete_template_dir", _boom)
    with pytest.raises(RuntimeError, match="storage down") as excinfo:
        await delete_template_dir("prompts/archive")
    assert excinfo.type is RuntimeError
    assert bus.publish_calls == []


async def test_delete_template_dir_partial_failure_still_broadcasts_evict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The store marks a failure once the provider's deletion began: some keys under the
    # prefix may be gone, so the eviction still fans out to siblings (idempotent — a spurious
    # evict costs one re-render) and the error propagates wrapped in a ``FleetBroadcastError``
    # carrying the fleet report. The self entry carries the failed local apply.
    fresh_referees(monkeypatch)
    provider = PartialDeleteStorage({"prompts/archive/a": b".a", "prompts/archive/b": b".b"})
    install_stored_file_ownership(monkeypatch, records_of(provider.items))
    evicted: list[object] = []
    bus = _install(
        monkeypatch,
        ResourceManager(
            provider,
            on_evicted=evicted.append,
            held_templates=app_held_templates,
            held_alone=agent_holders_of,
            stored_uses=EveryStoredIdUsable,
            deployment_media_id=no_media_of_this_deployment,
            load_served_media=unread_served_media,
            stored_ids_starting_with=stored_ids_starting_with,
        ),
        FakeBus(remotes=["serve-w1"]),
    )

    with pytest.raises(FleetBroadcastError, match="disk vanished mid-delete") as excinfo:
        await delete_template_dir("prompts/archive")

    cause = excinfo.value.__cause__
    assert isinstance(cause, PartialDirectoryDeleteError)
    assert cause.path == "prompts/archive"
    assert str(cause) == (
        "directory 'prompts/archive' delete failed after deletion began: OSError: disk vanished mid-delete"
    )
    assert isinstance(cause.__cause__, OSError)
    assert excinfo.value.report.op == "evict_template"
    assert len(bus.publish_calls) == 1
    op, targets, local = bus.publish_calls[0]
    assert op == {"op": "evict_template", "path": "prompts/archive", "prefix": True}
    assert targets is None
    assert local is not None
    assert local.outcome == OpOutcome.failed
    assert sorted(provider.items) == ["prompts/archive/b"]
    assert evicted == [TemplateEviction(path="prompts/archive", prefix=True)]


async def test_each_template_door_broadcasts_its_eviction_after_the_owner_share_is_released(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    # The share holds the owner's standing across the store write and a delete's held check; the fleet eviction
    # waits on every worker's reply, so it is published once the share is released.
    fresh_referees(monkeypatch)
    provider = InMemoryBytesStorage({"x.j2": b"x", "prompts/archive/a.j2": b"a"})
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    files.own("x.j2")
    files.own("prompts/archive/a.j2")
    manager = ResourceManager(
        provider,
        on_evicted=lambda _: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
        stored_ids_starting_with=stored_ids_starting_with,
    )
    bus = _install(monkeypatch, manager, FakeBus(remotes=["serve-w1"]))
    events = record_share_and_publish(monkeypatch, bus)
    record_held_checks(monkeypatch, manager, events)

    await upload_template("greeting.j2", "Hi {{ name }}")
    await delete_template("x.j2")
    await delete_template_dir("prompts/archive")

    assert events == [
        *("share held", "share released", "publish"),
        *("share held", "holders", "share released", "publish") * 2,
    ]
    assert sorted(provider.items) == ["greeting.j2"]
    assert files.records.keys() == {"greeting.j2"}


async def test_a_partial_template_directory_delete_broadcasts_after_the_owner_share_is_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh_referees(monkeypatch)
    provider = PartialDeleteStorage({"prompts/archive/a": b".a", "prompts/archive/b": b".b"})
    records = install_stored_file_ownership(monkeypatch, records_of(provider.items))
    manager = ResourceManager(
        provider,
        on_evicted=lambda _: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
        stored_ids_starting_with=stored_ids_starting_with,
    )
    bus = _install(monkeypatch, manager, FakeBus(remotes=["serve-w1"]))
    events = record_share_and_publish(monkeypatch, bus)
    record_held_checks(monkeypatch, manager, events)

    with pytest.raises(FleetBroadcastError, match="disk vanished mid-delete"):
        await delete_template_dir("prompts/archive")

    assert events == ["share held", "holders", "share released", "publish"]
    assert sorted(records.records) == ["prompts/archive/a", "prompts/archive/b"]


# -- a forked job child: the store changes there as in any process --


@pytest.fixture
def fork_child(monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership) -> SimpleNamespace:
    """The template doors run in a forked job child: a real manager over the registered provider, a non-member's bus."""
    fresh_referees(monkeypatch)
    provider = InMemoryBytesStorage()
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    bus = _install(
        monkeypatch,
        ResourceManager(
            provider,
            on_evicted=lambda _: None,
            held_templates=app_held_templates,
            held_alone=agent_holders_of,
            stored_uses=EveryStoredIdUsable,
            deployment_media_id=no_media_of_this_deployment,
            load_served_media=unread_served_media,
            stored_ids_starting_with=stored_ids_starting_with,
        ),
        fork_child_bus(),
    )
    return SimpleNamespace(provider=provider, bus=bus)


async def test_a_forked_job_child_s_template_upload_creates_the_object_and_its_record(
    fork_child: SimpleNamespace, files: MemoryStoredFileOwnership
) -> None:
    result = await upload_template("notes/a", "x")

    assert fork_child.provider.items["notes/a"] == b"x"
    assert list(files.records) == ["notes/a"]
    assert [local for _, _, local in fork_child.bus.publish_calls] == [None]
    assert [row["name"] for row in result["fanout"]["results"]] == ["backend-1"]


@pytest.mark.parametrize(
    "delete",
    [
        pytest.param(lambda: delete_template("notes/a"), id="file"),
        pytest.param(lambda: delete_template_dir("notes"), id="dir"),
    ],
)
async def test_a_forked_job_child_s_template_delete_removes_the_object_and_its_record(
    fork_child: SimpleNamespace, files: MemoryStoredFileOwnership, delete
) -> None:
    fork_child.provider.put("notes/a", b"x")
    files.own("notes/a")

    result = await delete()

    assert fork_child.provider.items == {}
    assert files.records == {}
    assert [local for _, _, local in fork_child.bus.publish_calls] == [None]
    assert [row["name"] for row in result["fanout"]["results"]] == ["backend-1"]


@pytest.mark.parametrize("name", ["....", "...", " ", "  ", "\t", " . "])
async def test_a_directory_delete_of_a_name_the_key_guard_admits_deletes_the_templates_stored_under_it(
    fork_child: SimpleNamespace, files: MemoryStoredFileOwnership, name: str
) -> None:
    fork_child.provider.put("notes/a", b"x")
    files.own("notes/a")
    await upload_template(f"{name}/a", "t")

    result = await delete_template_dir(name)

    assert result["path"] == name
    assert result["deleted"] is True
    assert sorted(fork_child.provider.items) == ["notes/a"]
    assert list(files.records) == ["notes/a"]


# -- a held object's delete is refused --


@pytest.fixture
def held_store(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A real manager over ``jq/gate`` and ``jq/free``, recording its evictions, behind a fleet bus."""
    provider = InMemoryBytesStorage({"jq/gate": b".a", "jq/free": b".b"})
    records = install_stored_file_ownership(monkeypatch, records_of(provider.items))
    evicted: list[object] = []
    bus = _install(
        monkeypatch,
        ResourceManager(
            provider,
            on_evicted=evicted.append,
            held_templates=app_held_templates,
            held_alone=agent_holders_of,
            stored_uses=EveryStoredIdUsable,
            deployment_media_id=no_media_of_this_deployment,
            load_served_media=unread_served_media,
            stored_ids_starting_with=stored_ids_starting_with,
        ),
        FakeBus(remotes=["serve-w1"]),
    )
    return SimpleNamespace(provider=provider, records=records, evicted=evicted, bus=bus)


_DELETES = [
    pytest.param(lambda: delete_template("jq/gate"), HELD_TEMPLATE_REFUSAL, "file jq/gate", id="file"),
    pytest.param(lambda: delete_template_dir("jq"), HELD_DIRECTORY_REFUSAL, "directory 'jq'", id="dir"),
]


@pytest.mark.parametrize(("delete", "refusal", "head"), _DELETES)
@pytest.mark.usefixtures("admin_caller")
async def test_a_held_delete_is_refused_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, held_store: SimpleNamespace, delete, refusal: str, head: str
) -> None:
    hold_jq_gate(monkeypatch)
    with pytest.raises(ConflictError) as excinfo:
        await delete()
    assert str(excinfo.value) == refusal
    assert excinfo.value.extra == {"holders": HELD_HOLDERS}
    assert sorted(held_store.provider.items) == ["jq/free", "jq/gate"]
    assert held_store.evicted == []
    assert held_store.bus.publish_calls == []


async def test_an_unheld_delete_succeeds(monkeypatch: pytest.MonkeyPatch, held_store: SimpleNamespace) -> None:
    hold_jq_gate(monkeypatch)
    assert (await delete_template("jq/free"))["deleted"] is True
    assert sorted(held_store.provider.items) == ["jq/gate"]
    assert len(held_store.bus.publish_calls) == 1


async def test_an_unheld_directory_delete_succeeds(
    monkeypatch: pytest.MonkeyPatch, held_store: SimpleNamespace
) -> None:
    fresh_referees(monkeypatch).register(hook_referee)
    held_store.provider.items.pop("jq/gate")
    held_store.records.records.pop("jq/gate")
    assert (await delete_template_dir("jq"))["deleted"] is True
    assert held_store.provider.items == {}


@pytest.mark.parametrize(("delete", "refusal", "head"), _DELETES)
async def test_a_referee_fault_fails_the_delete_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, held_store: SimpleNamespace, delete, refusal: str, head: str
) -> None:
    fresh_referees(monkeypatch).register(value_error_referee)
    with pytest.raises(OperationFailedError) as excinfo:
        await delete()
    assert str(excinfo.value) == f"{head} cannot be deleted: a holder could not be read (ValueError)"
    assert isinstance(excinfo.value.__cause__, HolderUnreadableError)
    assert isinstance(excinfo.value.__cause__.__cause__, ValueError)
    assert "'x'" not in str(excinfo.value)
    assert sorted(held_store.provider.items) == ["jq/free", "jq/gate"]
    assert held_store.bus.publish_calls == []


@pytest.mark.parametrize(
    ("referee", "fault"),
    [
        pytest.param(stored_preset_fault_referee, STORED_PRESET_FAULT, id="operation-failed"),
        pytest.param(store_unavailable_referee, STORE_UNAVAILABLE_FAULT, id="unavailable"),
    ],
)
@pytest.mark.parametrize(("delete", "refusal", "head"), _DELETES)
async def test_a_referees_own_operation_error_propagates_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    held_store: SimpleNamespace,
    delete,
    refusal: str,
    head: str,
    referee,
    fault: OperationError,
) -> None:
    fresh_referees(monkeypatch).register(referee)
    with pytest.raises(OperationError) as excinfo:
        await delete()
    assert excinfo.value is fault
    assert sorted(held_store.provider.items) == ["jq/free", "jq/gate"]
    assert held_store.bus.publish_calls == []


async def test_render_template_by_id(manager: RecordingTemplateStore) -> None:
    result = await render_template(TemplatedText(id="a.j2", kwargs={"name": "Z"}))
    assert "rendered:a.j2" in result["rendered"]


async def test_render_template_by_inline_content(manager: RecordingTemplateStore) -> None:
    result = await render_template(TemplatedText(content="Hi {{ name }}", kwargs={"name": "Z"}))
    assert "rendered:Hi {{ name }}" in result["rendered"]


async def test_render_template_guards_a_traversing_id(manager: RecordingTemplateStore) -> None:
    # A stored id is a caller-supplied logical key: an escaping id is a loud 400 at the
    # containment guard, before the store is reached.
    with pytest.raises(BadRequestError):
        await render_template(TemplatedText(id="../escape.j2"))


async def test_render_template_missing_id_is_not_found(
    manager: RecordingTemplateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _missing(text, locales=()) -> str:
        raise TemplateNotFoundError(
            f"references stored id {text.id!r}, which could not be fetched: Template {text.id!r} not found."
        )

    monkeypatch.setattr(manager, "render_templated_text", _missing)
    with pytest.raises(NotFoundError, match=r"gone\.j2"):
        await render_template(TemplatedText(id="gone.j2"))


async def test_list_templates_returns_the_stored_files_ids_in_reach(files: MemoryStoredFileOwnership) -> None:
    files.own("b.j2")
    files.own("a.j2")
    assert await list_templates() == ["a.j2", "b.j2"]


async def test_list_templates_without_a_provider_is_the_501(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    with pytest.raises(NoStorageProviderError):
        await list_templates()


async def test_clear_templates_cache(manager: RecordingTemplateStore) -> None:
    result = await clear_templates_cache()
    assert result["cleared"] is True
    assert result["fanout"]["mode"] == "local-only"
    assert manager.cleared is True


async def test_clear_templates_cache_broadcasts(monkeypatch: pytest.MonkeyPatch) -> None:
    # The manual escape hatch broadcasts ``clear_template_cache`` so every worker
    # cold-starts its compiled cache, not only the one that served the call.
    tm = RecordingTemplateStore()
    bus = _install(monkeypatch, tm, FakeBus(remotes=["serve-w1"]))

    result = await clear_templates_cache()

    assert tm.cleared is True
    assert bus.publish_calls == [
        (
            {"op": "clear_template_cache"},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload=None),
        )
    ]
    assert result["fanout"]["mode"] == "fleet"


# -- projection: the mutating ops carry destructiveHint ------------------------


def test_upload_and_delete_project_with_destructive_hint() -> None:
    reg = OperationRegistry()
    for op in (upload_template, delete_template, delete_template_dir, get_template, list_templates):
        reg.register(operation_metadata_of(op))

    app = SimpleNamespace(tools=ProjectedToolsRecorder())
    names = project_operations(
        app, ApiToolsConfig(expose_destructive=True), registry=reg, routes=routes_serving_every_operation_of(reg)
    )

    assert {"upload_template", "delete_template", "delete_template_dir", "get_template", "list_templates"} <= set(names)
    assert app.tools.registered["upload_template"]["annotations"].destructiveHint is True
    assert app.tools.registered["delete_template"]["annotations"].destructiveHint is True
    assert app.tools.registered["delete_template_dir"]["annotations"].destructiveHint is True
    assert app.tools.registered["get_template"]["annotations"] is None  # read, not destructive


# -- no storage provider: the tool edge answers the storage doors' message --------


async def test_without_a_storage_provider_a_projected_template_tool_raises_the_storage_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp.exceptions import ToolError

    tm = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    _install(monkeypatch, tm)
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    reg = OperationRegistry()
    reg.register(operation_metadata_of(list_templates))

    tools = projected_operation_tools(reg, ApiToolsConfig())

    with pytest.raises(ToolError, match=r"^storage needs a storage-provider plugin$"):
        await tools["list_templates"]()
