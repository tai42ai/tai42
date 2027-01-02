"""Op-level oracles for the storage operations.

``list_resources`` reads the storage provider and returns ``{"resources": [<stored file rows>]}``
with the resource ids SORTED (a deterministic order). The mutating ops project with
``destructiveHint``; ``list_resources`` (a read) does not.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.errors import OperationError
from tai42_contract.manifest import ApiToolsConfig
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.storage import Storage
from tai42_contract.template import TemplateEviction
from tests._fakes.served_routes import routes_serving_every_operation_of

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.models import OpOutcome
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
from tai42_skeleton.operations.storage import (
    delete_dir,
    delete_resource,
    list_resources,
    read_resource,
    stat_resource,
    storage_info,
    upload_resource,
)
from tai42_skeleton.storage.ownership import StoredFileOwnership, stored_ids_starting_with
from tai42_skeleton.template import HolderUnreadableError, PartialDirectoryDeleteError, ResourceManager
from tai42_skeleton.template.errors import NoStorageProviderError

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
from .._fakes.projected_tools import ProjectedToolsRecorder
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership, records_of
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


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


def _stage(provider: InMemoryBytesStorage, files: MemoryStoredFileOwnership, objects: dict) -> None:
    """Stage each of ``objects`` as a stored file of the deployment: its object and its record."""
    provider.items = dict(objects)
    for resource_id in objects:
        files.own(resource_id)


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership):
    def _install(provider: Storage | None) -> Storage | None:
        monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
        # A write evicts the template render state of what it wrote, here and fleet-wide.
        monkeypatch.setattr(
            instance.app,
            "_resource_manager_cache",
            ResourceManager(
                provider,
                on_evicted=instance.app._fire_template_evicted,
                held_templates=app_held_templates,
                held_alone=agent_holders_of,
                stored_uses=EveryStoredIdUsable,
                deployment_media_id=no_media_of_this_deployment,
                load_served_media=unread_served_media,
                stored_ids_starting_with=stored_ids_starting_with,
            ),
        )
        monkeypatch.setattr(instance.app, "_bus", FakeBus())
        set_ownership_gate(monkeypatch, enable=False)
        return provider

    return _install


# -- list_resources ------------------


async def test_list_resources_returns_sorted_resources_object(install, files) -> None:
    provider = install(InMemoryBytesStorage())
    _stage(provider, files, {"b.j2": b"", "a.j2": b""})
    # Returns ``{"resources": [...]}`` with the rows sorted by id, each carrying its ownership fields.
    assert await list_resources() == {
        "resources": [
            {"id": key, **StoredFileOwnership(owner="deployment").model_dump(mode="json")} for key in ("a.j2", "b.j2")
        ]
    }


async def test_list_resources_501_without_provider(install) -> None:
    install(None)
    with pytest.raises(NoStorageProviderError):
        await list_resources()


# -- op characterization -------------------------------------------------------


_STORAGE_ROUTER = "tai42_skeleton.routers.storage"
_TEMPLATES_ROUTER = "tai42_skeleton.routers.templates"


async def test_storage_info_absent(install, monkeypatch: pytest.MonkeyPatch) -> None:
    install(None)
    monkeypatch.setattr(instance.app, "effective_router_modules", lambda: [_STORAGE_ROUTER, _TEMPLATES_ROUTER])
    assert await storage_info() == {
        "present": False,
        "provider": None,
        "module": None,
        "surfaces": ["storage", "templates"],
    }


@pytest.mark.parametrize(
    ("modules", "surfaces"),
    [
        ([_STORAGE_ROUTER], ["storage"]),
        ([_TEMPLATES_ROUTER], ["templates"]),
        (["tai42_skeleton.routers.tools", _TEMPLATES_ROUTER, _STORAGE_ROUTER], ["storage", "templates"]),
        (["tai42_skeleton.routers.tools"], []),
    ],
)
async def test_storage_info_surfaces_follow_the_effective_router_list(
    install, monkeypatch: pytest.MonkeyPatch, modules: list[str], surfaces: list[str]
) -> None:
    provider = install(InMemoryBytesStorage())
    monkeypatch.setattr(instance.app, "effective_router_modules", lambda: modules)
    assert await storage_info() == {
        "present": True,
        "provider": "InMemoryBytesStorage",
        "module": type(provider).__module__,
        "surfaces": surfaces,
    }


async def test_storage_info_before_start_raises(install, monkeypatch: pytest.MonkeyPatch) -> None:
    install(None)
    monkeypatch.setattr(instance.app, "effective_router_modules", lambda: None)
    with pytest.raises(RuntimeError, match="storage_info needs a started deployment"):
        await storage_info()


async def test_stat_resource_of_a_stored_file_whose_object_is_missing_is_not_found(install, files) -> None:
    install(InMemoryBytesStorage())
    files.own("x")
    with pytest.raises(NotFoundError) as caught:
        await stat_resource("x")
    assert caught.value.message == "resource 'x' not found"


async def test_upload_resource_requires_exactly_one_content(install) -> None:
    install(InMemoryBytesStorage())
    from tai42_skeleton.operations.errors import BadRequestError

    with pytest.raises(BadRequestError, match="exactly one"):
        await upload_resource("a", content_text="t", content_base64="eA==")
    with pytest.raises(BadRequestError, match="exactly one"):
        await upload_resource("a")


_NAMES = "a key is '/'-separated names with no empty, '.' or '..' segment"
_NO_BACKSLASH_OR_NUL = "a key holds no backslash and no NUL"
_NON_CANONICAL = [*((key, _NAMES) for key in ["a//b", "./x", "x/.", "x/", "../x"]), ("a\\b", _NO_BACKSLASH_OR_NUL)]


def _non_canonical(key: str, clause: str) -> str:
    return f"non-canonical store key {key!r}: {clause}"


@pytest.mark.parametrize(("key", "clause"), _NON_CANONICAL)
async def test_every_key_taking_storage_operation_refuses_a_non_canonical_key(
    install, files, key: str, clause: str
) -> None:
    provider = install(InMemoryBytesStorage())
    _stage(provider, files, {"x": b"kept", "a/b": b"kept"})
    before = dict(provider.items)
    for call in (
        lambda: upload_resource(key, content_text="t"),
        lambda: stat_resource(key),
        lambda: read_resource(key),
        lambda: delete_resource(key),
        lambda: delete_dir(key),
    ):
        with pytest.raises(BadRequestError) as caught:
            await call()
        assert caught.value.message == _non_canonical(key, clause)
    assert provider.items == before


async def test_list_resources_lists_only_the_stored_files_and_reaches_no_other_object(install) -> None:
    provider = install(InMemoryBytesStorage())
    await upload_resource("notes/b.txt", content_text="n")
    provider.items["inbound-media/x"] = png()
    assert [row["id"] for row in (await list_resources())["resources"]] == ["notes/b.txt"]
    for act in (stat_resource, read_resource, delete_resource):
        with pytest.raises(RecordOutOfReachError, match=r"^file inbound-media/x is not yours or does not exist$"):
            await act("inbound-media/x")
    assert "inbound-media/x" in provider.items


async def test_upload_resource_rejects_non_string_content(install) -> None:
    # The HTTP extractor passes the raw body through; the op guards non-string
    # content that the MCP tool schema (str | None) would already reject.
    install(InMemoryBytesStorage())
    from tai42_skeleton.operations.errors import BadRequestError

    with pytest.raises(BadRequestError, match="'content_text' must be a string"):
        await upload_resource("a", content_text=123)  # pyright: ignore[reportArgumentType] - the number a body can hold is what the upload refuses as a text
    with pytest.raises(BadRequestError, match="'content_base64' must be a base64 string"):
        await upload_resource("a", content_base64=123)  # pyright: ignore[reportArgumentType] - the number a body can hold is what the upload refuses as base64


async def test_delete_resource_of_no_stored_file_is_out_of_reach(install) -> None:
    install(InMemoryBytesStorage())
    with pytest.raises(RecordOutOfReachError, match=r"^file nope.txt is not yours or does not exist$"):
        await delete_resource("nope.txt")


# -- a held object's delete is refused -----------------------------------------


@pytest.fixture
def held_store(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A real manager over ``jq/gate`` and ``jq/free``, recording its evictions, behind a fleet bus."""
    provider = InMemoryBytesStorage({"jq/gate": b".a", "jq/free": b".b"})
    evicted: list[object] = []
    bus = FakeBus(remotes=["serve-w1"])
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    monkeypatch.setattr(
        instance.app,
        "_resource_manager_cache",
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
    )
    monkeypatch.setattr(instance.app, "_bus", bus)
    records = install_stored_file_ownership(monkeypatch, records_of(provider.items))
    set_ownership_gate(monkeypatch, enable=False)
    return SimpleNamespace(provider=provider, records=records, evicted=evicted, bus=bus)


_DELETES = [
    pytest.param(lambda: delete_resource("jq/gate"), HELD_TEMPLATE_REFUSAL, "file jq/gate", id="file"),
    pytest.param(lambda: delete_dir("jq"), HELD_DIRECTORY_REFUSAL, "directory 'jq'", id="dir"),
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
    assert await delete_resource("jq/free") == {"id": "jq/free", "deleted": True}
    assert sorted(held_store.provider.items) == ["jq/gate"]
    assert len(held_store.bus.publish_calls) == 1


async def test_an_unheld_directory_delete_succeeds(
    monkeypatch: pytest.MonkeyPatch, held_store: SimpleNamespace
) -> None:
    fresh_referees(monkeypatch).register(hook_referee)
    held_store.provider.items.pop("jq/gate")
    held_store.records.records.pop("jq/gate")
    assert await delete_dir("jq") == {"dir": "jq", "deleted": True}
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


async def test_a_partial_directory_delete_still_broadcasts_evict(monkeypatch: pytest.MonkeyPatch) -> None:
    # The store marks a failure once the provider's deletion began: some keys under the
    # prefix may be gone, so the eviction still fans out to siblings (idempotent — a spurious
    # evict costs one re-render) and the error propagates wrapped in a ``FleetBroadcastError``
    # carrying the fleet report. The self entry carries the failed local apply.
    fresh_referees(monkeypatch)
    provider = PartialDeleteStorage({"prompts/archive/a": b".a", "prompts/archive/b": b".b"})
    evicted: list[object] = []
    bus = FakeBus(remotes=["serve-w1"])
    install_stored_file_ownership(monkeypatch, records_of(provider.items))
    set_ownership_gate(monkeypatch, enable=False)
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    monkeypatch.setattr(
        instance.app,
        "_resource_manager_cache",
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
    )
    monkeypatch.setattr(instance.app, "_bus", bus)

    with pytest.raises(FleetBroadcastError, match="disk vanished mid-delete") as excinfo:
        await delete_dir("prompts/archive")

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


async def test_each_storage_door_broadcasts_its_eviction_after_the_owner_share_is_released(
    monkeypatch: pytest.MonkeyPatch, held_store: SimpleNamespace
) -> None:
    # The share holds the owner's standing across the store write and a delete's held check; the fleet eviction
    # waits on every worker's reply, so it is published once the share is released.
    fresh_referees(monkeypatch)
    events = record_share_and_publish(monkeypatch, held_store.bus)
    record_held_checks(monkeypatch, instance.app.storage.resource_manager, events)

    await upload_resource("notes/a.txt", content_text="a")
    await delete_resource("jq/free")
    await delete_dir("jq")

    assert events == [
        *("share held", "share released", "publish"),
        *("share held", "holders", "share released", "publish") * 2,
    ]


async def test_a_failed_store_write_holds_and_releases_the_share_and_broadcasts_nothing(
    install, files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = install(InMemoryBytesStorage())

    async def refuse(path: str, content: str) -> None:
        raise ValueError("the provider refuses this content")

    monkeypatch.setattr(provider, "upload", refuse)
    bus = FakeBus(remotes=["serve-w1"])
    monkeypatch.setattr(instance.app, "_bus", bus)
    events = record_share_and_publish(monkeypatch, bus)

    with pytest.raises(BadRequestError, match="the provider refuses this content"):
        await upload_resource("notes/a.txt", content_text="a")

    assert events == ["share held", "share released"]
    assert bus.publish_calls == []
    assert files.records == {}


async def test_a_partial_directory_delete_broadcasts_after_the_owner_share_is_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh_referees(monkeypatch)
    provider = PartialDeleteStorage({"prompts/archive/a": b".a", "prompts/archive/b": b".b"})
    bus = FakeBus(remotes=["serve-w1"])
    records = install_stored_file_ownership(monkeypatch, records_of(provider.items))
    set_ownership_gate(monkeypatch, enable=False)
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    monkeypatch.setattr(
        instance.app,
        "_resource_manager_cache",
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
    )
    monkeypatch.setattr(instance.app, "_bus", bus)
    events = record_share_and_publish(monkeypatch, bus)
    record_held_checks(monkeypatch, instance.app.storage.resource_manager, events)

    with pytest.raises(FleetBroadcastError, match="disk vanished mid-delete"):
        await delete_dir("prompts/archive")

    assert events == ["share held", "holders", "share released", "publish"]
    assert sorted(records.records) == ["prompts/archive/a", "prompts/archive/b"]


# -- a forked job child: the store changes there as in any process -----------------------------


@pytest.fixture
def fork_child(install, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The storage doors run in a forked job child: a provider, its records, a non-member's bus."""
    provider = install(InMemoryBytesStorage())
    bus = fork_child_bus()
    monkeypatch.setattr(instance.app, "_bus", bus)
    return SimpleNamespace(provider=provider, bus=bus)


async def test_a_forked_job_child_s_upload_creates_the_object_and_its_record(
    fork_child: SimpleNamespace, files: MemoryStoredFileOwnership
) -> None:
    assert await upload_resource("notes/a", content_text="x") == {"id": "notes/a", "stored": True}

    assert fork_child.provider.items["notes/a"] == b"x"
    assert list(files.records) == ["notes/a"]
    assert fork_child.bus.publish_calls == [({"op": "evict_template", "path": "notes/a"}, None, None)]


async def test_a_forked_job_child_s_upload_over_a_stored_file_writes_the_owner_s_edit(
    fork_child: SimpleNamespace, files: MemoryStoredFileOwnership
) -> None:
    _stage(fork_child.provider, files, {"notes/a": b"x"})

    await upload_resource("notes/a", content_text="edited")

    assert fork_child.provider.items["notes/a"] == b"edited"


@pytest.mark.parametrize(
    "delete",
    [
        pytest.param(lambda: delete_resource("notes/a"), id="file"),
        pytest.param(lambda: delete_dir("notes"), id="dir"),
    ],
)
async def test_a_forked_job_child_s_delete_removes_the_object_and_its_record(
    fork_child: SimpleNamespace, files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch, delete
) -> None:
    fresh_referees(monkeypatch)
    _stage(fork_child.provider, files, {"notes/a": b"x"})

    await delete()

    assert fork_child.provider.items == {}
    assert files.records == {}
    assert [local for _, _, local in fork_child.bus.publish_calls] == [None]


# -- projection: the mutating ops carry destructiveHint ------------------------


def test_projection_destructive_hints() -> None:
    reg = OperationRegistry()
    for op in (upload_resource, delete_resource, delete_dir, list_resources, storage_info):
        reg.register(operation_metadata_of(op))

    app = SimpleNamespace(tools=ProjectedToolsRecorder())
    names = project_operations(
        app, ApiToolsConfig(expose_destructive=True), registry=reg, routes=routes_serving_every_operation_of(reg)
    )

    assert {"upload_resource", "delete_resource", "delete_dir", "list_resources", "storage_info"} == set(names)
    for name in ("upload_resource", "delete_resource", "delete_dir"):
        assert app.tools.registered[name]["annotations"].destructiveHint is True
    assert app.tools.registered["list_resources"]["annotations"] is None  # read
    assert app.tools.registered["storage_info"]["annotations"] is None  # read


async def test_upload_resource_path_conflict_maps_to_409(install, files) -> None:
    from tai42_contract.storage import StoragePathConflictError

    from tai42_skeleton.operations.errors import ConflictError

    class _ConflictingStorage(InMemoryBytesStorage):
        async def upload(self, path: str, content: str) -> None:
            raise StoragePathConflictError(path, ["a/b/c.j2"])

    install(_ConflictingStorage())
    files.own("a/b/c.j2")
    with pytest.raises(ConflictError) as exc:
        await upload_resource("a/b", content_text="hi")
    assert exc.value.status == 409
    assert "a/b/c.j2" in exc.value.message


# -- read_resource ----------------------------------------------------------------


async def test_read_resource_answers_a_text_entry(install, files) -> None:
    provider = install(InMemoryBytesStorage())
    provider.put("notes/todo.txt", b"buy milk\n", "text/plain")
    files.own("notes/todo.txt")
    assert await read_resource("notes/todo.txt") == {
        "kind": "text",
        "id": "notes/todo.txt",
        "content_type": "text/plain",
        "size": 9,
        "content": "buy milk\n",
    }


async def test_read_resource_answers_a_document_entry_with_the_extracted_text(install, files) -> None:
    provider = install(InMemoryBytesStorage())
    _stage(provider, files, {"docs/notes.pdf": NOTES_PDF})
    entry = await read_resource("docs/notes.pdf")
    assert entry["kind"] == "document"
    assert "Quarterly notes" in entry["content"]
    assert "schema" not in entry


async def test_read_resource_answers_a_binary_entry_with_no_schema(install, files) -> None:
    provider = install(InMemoryBytesStorage())
    image = png()
    provider.put("img/a.png", image, "image/png")
    files.own("img/a.png")
    assert await read_resource("img/a.png") == {
        "kind": "binary",
        "id": "img/a.png",
        "content_type": "image/png",
        "size": len(image),
    }


async def test_read_resource_of_a_stored_file_whose_object_is_missing_is_not_found(install, files) -> None:
    install(InMemoryBytesStorage())
    files.own("nope.txt")
    with pytest.raises(NotFoundError, match=r"^resource 'nope\.txt' not found$"):
        await read_resource("nope.txt")


async def test_read_resource_without_a_provider_is_the_501(install) -> None:
    install(None)
    with pytest.raises(NoStorageProviderError):
        await read_resource("a.txt")


async def test_read_resource_refuses_an_extractors_failure_with_its_text(install, files) -> None:
    provider = install(InMemoryBytesStorage())
    _stage(provider, files, {"docs/locked.pdf": locked_pdf()})
    with pytest.raises(BadRequestError) as locked:
        await read_resource("docs/locked.pdf")
    assert locked.value.message == f"resource 'docs/locked.pdf' cannot be loaded: {LOCKED_PDF_MESSAGE}"


async def test_read_resource_serves_a_csv_with_uneven_rows_as_its_text(install, files) -> None:
    provider = install(InMemoryBytesStorage())
    _stage(provider, files, {"data/scores.csv": RAGGED_CSV})
    entry = await read_resource("data/scores.csv")
    assert (entry["kind"], entry["content"]) == ("text", RAGGED_CSV.decode())


@pytest.mark.usefixtures("files_extra_missing")
async def test_read_resource_without_the_files_extra_is_the_501(install, files) -> None:
    provider = install(InMemoryBytesStorage())
    _stage(provider, files, {"a.txt": b"hello"})
    with pytest.raises(NotSupportedError) as caught:
        await read_resource("a.txt")
    assert caught.value.message == FILES_INSTALL_LINE
    assert caught.value.extra == {"code": "files-not-configured"}


@pytest.mark.usefixtures("files_extra_missing")
async def test_the_projected_read_resource_tool_raises_the_install_line(install, files) -> None:
    from fastmcp.exceptions import ToolError

    from tai42_skeleton.operations.projection import _make_tool

    provider = install(InMemoryBytesStorage())
    _stage(provider, files, {"a.txt": b"hello"})
    tool = _make_tool(operation_metadata_of(read_resource))
    with pytest.raises(ToolError) as caught:
        await tool(resource_id="a.txt")
    assert str(caught.value) == FILES_INSTALL_LINE
