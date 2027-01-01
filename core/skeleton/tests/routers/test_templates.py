"""Templates router: list/get/upload/delete/render/clear-cache + the write-path
traversal guard."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.presets import PresetBody
from tai42_contract.template import TemplateBodyError, TemplateNotFoundError
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.access_control.store as ac_store_module
import tai42_skeleton.operations.templates as templates_ops
import tai42_skeleton.routers.templates as router
from tai42_skeleton.app import instance, template_delete_referees
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.storage.ownership import stored_ids_starting_with
from tai42_skeleton.storage.stored_files import StoredFileUses
from tai42_skeleton.template import ResourceManager

from .._fakes.bus import FakeBus
from .._fakes.caller_reach import bound_caller
from .._fakes.content_fixtures import (
    FILES_INSTALL_LINE,
    JAVASCRIPT,
    LOCKED_PDF_MESSAGE,
    NOTES_PDF,
    RAGGED_CSV,
    SQL,
    SQL_LATIN1,
    locked_pdf,
)
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.owned_records import FixtureRecord, registered_records
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_agents import serve_stored_agents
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
    app_held_templates,
    fresh_referees,
    hold_jq_gate,
)
from .._fakes.template_store import RecordingTemplateStore
from .._http_responses import response_data, response_error, response_json
from .._process_app import run_in_app_context
from ._json_body_stand_in import json_body_stand_in


@pytest.fixture(autouse=True)
def files(monkeypatch) -> MemoryStoredFileOwnership:
    """The stored files' records in memory, access control off, a provider registered: each test stages its own."""
    monkeypatch.setattr(instance.app._storage_registry, "_provider", InMemoryBytesStorage())
    set_ownership_gate(monkeypatch, enable=False)
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


@pytest.fixture
def manager(monkeypatch):
    tm = RecordingTemplateStore()
    fake_app = SimpleNamespace(storage=SimpleNamespace(resource_manager=tm))
    # The handlers are thin adapters over operations.templates; the business logic
    # reads ``tai42_app`` from the OP module, so the fake is installed there (the
    # same module-local ``tai42_app`` symbol the handlers resolve at call time).
    monkeypatch.setattr(templates_ops, "tai42_app", fake_app)
    # The write ops broadcast the eviction over the worker bus, so a recording bus is
    # installed for the ``broadcast`` primitive; with no remotes the fan-out is local-only.
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    return tm


async def test_list(manager, files):
    files.own("b.j2")
    files.own("a.j2")
    resp = await router.list_templates(json_body_stand_in())
    assert response_data(resp) == ["a.j2", "b.j2"]


async def test_get_missing_id_400(manager):
    resp = await router.get_template(json_body_stand_in({}))
    assert resp.status_code == 400


async def test_get_invalid_json_400(manager):
    resp = await router.get_template(json_body_stand_in(ValueError("bad json")))
    assert resp.status_code == 400
    assert "invalid JSON body" in response_error(resp)


async def test_get_non_object_body_400(manager):
    resp = await router.get_template(json_body_stand_in("a string"))
    assert resp.status_code == 400
    assert "must be a JSON object" in response_error(resp)


async def test_upload(manager):
    resp = await router.upload_template(json_body_stand_in({"path": "dir/x.j2", "content": "hi"}))
    assert resp.status_code == 200
    assert manager.uploaded == {"dir/x.j2": "hi"}


@pytest.mark.parametrize("bad", ["/abs.j2", "../escape.j2", "a/../../etc", "back\\slash"])
async def test_upload_traversal_rejected(manager, bad):
    resp = await router.upload_template(json_body_stand_in({"path": bad, "content": "x"}))
    assert resp.status_code == 400
    assert manager.uploaded == {}


async def test_upload_directory_id_collision_is_409(manager, files, monkeypatch):
    # An id that still names a directory holding templates can't also become a
    # file: the provider's typed conflict maps to a 409 naming the templates.
    from tai42_contract.storage import StoragePathConflictError

    async def _conflict(path, content):
        raise StoragePathConflictError(path, ["dir/x.j2", "dir/y.j2"])

    files.own("dir/x.j2")
    files.own("dir/y.j2")
    monkeypatch.setattr(manager, "upload_template", _conflict)
    resp = await router.upload_template(json_body_stand_in({"path": "dir", "content": "hi"}))
    assert resp.status_code == 409
    assert response_error(resp) == (
        "cannot upload template 'dir': it collides with stored objects: 'dir/x.j2', 'dir/y.j2'; delete them first"
    )


async def test_upload_beneath_a_file_id_is_409_naming_the_file_without_placing_it_under_the_path(
    manager, files, monkeypatch
):
    # An object cannot be stored beneath an id held as a file: the id in the way sits above the path.
    from tai42_contract.storage import StoragePathConflictError

    async def _conflict(path, content):
        raise StoragePathConflictError(path, ["d"])

    files.own("d")
    monkeypatch.setattr(manager, "upload_template", _conflict)
    resp = await router.upload_template(json_body_stand_in({"path": "d/x", "content": "hi"}))
    assert resp.status_code == 409
    assert (
        response_error(resp) == "cannot upload template 'd/x': it collides with stored objects: 'd'; delete them first"
    )


@pytest.mark.parametrize(
    ("handler", "path", "refusal"),
    [
        (router.delete_template, "jq/gate", HELD_TEMPLATE_REFUSAL),
        (router.delete_template_dir, "jq", HELD_DIRECTORY_REFUSAL),
    ],
    ids=["file", "dir"],
)
@pytest.mark.usefixtures("admin_caller")
async def test_a_held_delete_is_409_naming_its_holders(monkeypatch, files, handler, path, refusal):
    provider = InMemoryBytesStorage({"jq/gate": b".a"})
    files.own("jq/gate")
    fake_app = SimpleNamespace(
        storage=SimpleNamespace(
            resource_manager=ResourceManager(
                provider,
                on_evicted=instance.app._fire_template_evicted,
                held_templates=app_held_templates,
                held_alone=agent_holders_of,
                stored_uses=EveryStoredIdUsable,
                deployment_media_id=no_media_of_this_deployment,
                load_served_media=unread_served_media,
                stored_ids_starting_with=stored_ids_starting_with,
            )
        )
    )
    monkeypatch.setattr(templates_ops, "tai42_app", fake_app)
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    hold_jq_gate(monkeypatch)
    resp = await handler(json_body_stand_in({"path": path}))
    assert resp.status_code == 409
    assert response_json(resp) == {"error": refusal, "holders": HELD_HOLDERS}
    assert list(provider.items) == ["jq/gate"]


_POLICY_ROWS = [
    ("alice", {"condition": {"id": "jq/gate"}, "policy_data": {}}),
    ("key-1", {"condition": {"id": "jq/gate"}, "policy_data": {KEY_FINGERPRINT_CLAIM: "fp"}}),
]


def _identities_name_jq_gate(monkeypatch) -> InMemoryBytesStorage:
    """A stored ``jq/gate`` that principal ``alice`` and api key ``key-1`` name, read by the
    platform's access-control referee as the only template-delete referee."""
    provider = InMemoryBytesStorage({"jq/gate": b".a"})
    install_stored_file_ownership(monkeypatch, records_of(provider.items))
    fake_app = SimpleNamespace(
        storage=SimpleNamespace(
            resource_manager=ResourceManager(
                provider,
                on_evicted=instance.app._fire_template_evicted,
                held_templates=app_held_templates,
                held_alone=agent_holders_of,
                stored_uses=EveryStoredIdUsable,
                deployment_media_id=no_media_of_this_deployment,
                load_served_media=unread_served_media,
                stored_ids_starting_with=stored_ids_starting_with,
            )
        )
    )
    monkeypatch.setattr(templates_ops, "tai42_app", fake_app)
    monkeypatch.setattr(instance.app, "_bus", FakeBus())

    async def policies():
        return _POLICY_ROWS

    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: True)
    monkeypatch.setattr(
        ac_store_module, "access_control_store", lambda: SimpleNamespace(list_conditioned_policies=policies)
    )
    serve_stored_agents(monkeypatch, {})
    fresh_referees(monkeypatch).register(template_delete_referees._access_control_referee)
    return provider


async def test_a_role_member_refused_delete_counts_the_identities_and_reads_who_removes_them(monkeypatch):
    provider = _identities_name_jq_gate(monkeypatch)
    with bound_caller(monkeypatch, {"templates": "write"}):
        resp = await router.delete_template(json_body_stand_in({"path": "jq/gate"}))
    assert resp.status_code == 409
    body = response_json(resp)
    assert body["error"] == (
        "file jq/gate cannot be deleted — held by:\n"
        "- principal: 1 not readable with your role\n"
        "- api key: 1 not readable with your role\n"
        "ask someone with access to 'access-control' to remove those references first"
    )
    assert not any(user in json.dumps(body) for user in ("alice", "key-1"))
    assert list(provider.items) == ["jq/gate"]


def test_with_access_control_off_a_refused_delete_over_http_names_the_identities(monkeypatch):
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    reset_all_settings()
    provider = _identities_name_jq_gate(monkeypatch)
    app = Starlette(
        routes=[Route("/api/delete-template", router.delete_template, methods=["POST"])],
        middleware=instance.app._base_middleware(None, stream_path="/mcp", carries_replies=False),
    )
    try:
        with TestClient(app) as client:
            resp = client.post("/api/delete-template", json={"path": "jq/gate"})
    finally:
        reset_all_settings()
    assert resp.status_code == 409
    assert resp.json()["error"] == (
        "file jq/gate cannot be deleted — held by:\n"
        "- principal 'alice' names 'jq/gate' at condition\n"
        "- api key 'key-1' names 'jq/gate' at condition\n"
        "remove those references first"
    )
    assert list(provider.items) == ["jq/gate"]


def _deleted_beside_a_preset(monkeypatch, files, **fields):
    """The delete door's answer for a stored ``maps/shape`` beside a preset of ``fields``, and what is left stored."""
    provider = InMemoryBytesStorage({"maps/shape": b"."})
    files.own("maps/shape")
    preset = PresetBody.model_validate(
        {"base_tool": "echo", "description": "d", "input_schema": {"type": "object"}, **fields}
    )
    answers = []

    async def bodies(_facet):
        return {"p": preset}

    async def delete() -> None:
        registered_records(monkeypatch, {"presets": {"p": FixtureRecord(owner="maker")}})
        fresh_referees(monkeypatch).register(template_delete_referees._preset_referee)
        with monkeypatch.context() as while_deleting:
            while_deleting.setattr(instance.app, "_bus", FakeBus())
            answers.append(await router.delete_template(json_body_stand_in({"path": "maps/shape"})))

    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: True)
    monkeypatch.setattr(type(instance.app._presets_facet), "list_active_bodies", bodies)
    serve_stored_agents(monkeypatch, {})
    resource_manager = ResourceManager(
        provider,
        on_evicted=instance.app._fire_template_evicted,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
        stored_ids_starting_with=stored_ids_starting_with,
    )
    fake_app = SimpleNamespace(storage=SimpleNamespace(resource_manager=resource_manager))
    monkeypatch.setattr(templates_ops, "tai42_app", fake_app)
    run_in_app_context({"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["echo"]}]}, delete)
    return answers[0], list(provider.items)


@pytest.mark.parametrize("field", ["input_map", "output_map"])
@pytest.mark.usefixtures("admin_caller")
def test_deleting_the_file_a_preset_s_map_names_is_409_naming_the_preset(monkeypatch, files, field):
    resp, stored = _deleted_beside_a_preset(monkeypatch, files, **{field: {"id": "maps/shape"}})
    assert resp.status_code == 409
    assert response_error(resp) == (
        "file maps/shape cannot be deleted — held by:\n"
        f"- preset 'p' names 'maps/shape' at {field}\n"
        "remove those references first"
    )
    assert stored == ["maps/shape"]


@pytest.mark.parametrize("field", ["input_map", "output_map"])
@pytest.mark.usefixtures("admin_caller")
def test_a_file_a_preset_s_map_names_only_under_ignore_missing_is_deleted(monkeypatch, files, field):
    optional = {"content": "{% include 'maps/shape' ignore missing %}."}
    resp, stored = _deleted_beside_a_preset(monkeypatch, files, **{field: optional})
    assert resp.status_code == 200
    assert stored == []


async def test_delete_traversal_rejected(manager):
    resp = await router.delete_template(json_body_stand_in({"path": "../secret"}))
    assert resp.status_code == 400
    assert manager.deleted == []


async def test_delete(manager, files):
    files.own("x.j2")
    resp = await router.delete_template(json_body_stand_in({"path": "x.j2"}))
    assert resp.status_code == 200
    assert manager.deleted == ["x.j2"]


async def test_delete_of_no_stored_file_is_404(manager):
    resp = await router.delete_template(json_body_stand_in({"path": "never-existed.j2"}))
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "file never-existed.j2 is not yours or does not exist"}
    assert manager.deleted == []


async def test_delete_dir(manager, files):
    files.own("prompts/archive/a.j2")
    resp = await router.delete_template_dir(json_body_stand_in({"path": "prompts/archive"}))
    assert resp.status_code == 200
    data = response_data(resp)
    assert data["path"] == "prompts/archive"
    assert data["deleted"] is True
    assert manager.deleted == ["prompts/archive"]


@pytest.mark.parametrize("bad", ["/abs", "../escape", "a/../../etc", "back\\slash"])
async def test_delete_dir_traversal_rejected(manager, bad):
    resp = await router.delete_template_dir(json_body_stand_in({"path": bad}))
    assert resp.status_code == 400
    assert manager.deleted == []


async def test_delete_dir_holding_no_stored_file_is_404(manager):
    # A directory holding none of the caller's stored files is a loud 404, not a silent no-op.
    resp = await router.delete_template_dir(json_body_stand_in({"path": "prompts/gone"}))
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "directory 'prompts/gone' holds no file of yours or does not exist"}
    assert manager.deleted == []


_NON_CANONICAL = ["./a", "a/../b", "a//b", "a/", "/a", ".", "a/.."]


def _non_canonical(key: str) -> str:
    return f"non-canonical store key {key!r}: a key is '/'-separated names with no empty, '.' or '..' segment"


@pytest.mark.parametrize("key", _NON_CANONICAL)
async def test_every_template_route_refuses_a_non_canonical_key(manager, key):
    responses = [
        await router.upload_template(json_body_stand_in({"path": key, "content": "x"})),
        await router.delete_template(json_body_stand_in({"path": key})),
        await router.delete_template_dir(json_body_stand_in({"path": key})),
        await router.get_template(json_body_stand_in({"template_id": key})),
        await router.render_template(json_body_stand_in({"text": {"id": key}})),
    ]
    for resp in responses:
        assert resp.status_code == 400
        assert response_json(resp) == {"error": _non_canonical(key)}
    assert manager.uploaded == {}
    assert manager.deleted == []


async def test_a_canonical_nested_key_passes_the_template_routes(manager):
    resp = await router.upload_template(json_body_stand_in({"path": "a/b.txt", "content": "x"}))
    assert resp.status_code == 200
    assert manager.uploaded == {"a/b.txt": "x"}


@pytest.mark.parametrize("bad", ["/abs.j2", "../escape.j2", "a/../../etc", "back\\slash"])
async def test_get_template_id_traversal_rejected(manager, bad):
    resp = await router.get_template(json_body_stand_in({"template_id": bad}))
    assert resp.status_code == 400


@pytest.mark.parametrize("bad", ["/abs.j2", "../escape.j2", "a/../../etc", "back\\slash"])
async def test_render_template_id_traversal_rejected(manager, bad):
    resp = await router.render_template(json_body_stand_in({"text": {"id": bad}}))
    assert resp.status_code == 400


async def test_render_legit_template_id_passes(manager):
    resp = await router.render_template(json_body_stand_in({"text": {"id": "dir/ok.j2"}}))
    assert resp.status_code == 200


async def test_render_requires_source(manager):
    resp = await router.render_template(json_body_stand_in({}))
    assert resp.status_code == 400


@pytest.mark.parametrize("bad", [123, {"nested": "object"}, ["a", "b"], True])
async def test_render_non_string_content_rejected(manager, bad):
    """A non-string inline ``content`` is refused with a clean 400 before it can
    reach Jinja and surface as a 500."""
    resp = await router.render_template(json_body_stand_in({"text": {"content": bad}}))
    assert resp.status_code == 400


async def test_render(manager):
    resp = await router.render_template(json_body_stand_in({"text": {"id": "a.j2", "kwargs": {"name": "Z"}}}))
    assert "rendered:a.j2" in response_data(resp)["rendered"]


async def test_clear_cache(manager):
    resp = await router.clear_templates_cache(json_body_stand_in())
    assert response_data(resp)["cleared"] is True
    assert manager.cleared is True


# --- error mapping: 404 on missing, 400 on author error, 500 on infra --------


async def test_render_missing_template_404(manager, monkeypatch):
    async def _missing(text, locales=()):
        raise TemplateNotFoundError(
            f"references stored id {text.id!r}, which could not be fetched: Template {text.id!r} not found."
        )

    monkeypatch.setattr(manager, "render_templated_text", _missing)
    resp = await router.render_template(json_body_stand_in({"text": {"id": "gone.j2"}}))
    assert resp.status_code == 404
    assert response_error(resp) == (
        "text references stored id 'gone.j2', which could not be fetched: Template 'gone.j2' not found."
    )


async def test_render_bad_jinja_400(manager, monkeypatch):
    async def _broken(text, locales=()):
        raise TemplateBodyError("is not a renderable template: bad syntax")

    monkeypatch.setattr(manager, "render_templated_text", _broken)
    resp = await router.render_template(json_body_stand_in({"text": {"content": "{{ oops"}}))
    assert resp.status_code == 400
    assert response_error(resp) == "text is not a renderable template: bad syntax"


async def test_render_both_content_and_id_400(manager):
    resp = await router.render_template(json_body_stand_in({"text": {"content": "hi", "id": "a.j2"}}))
    assert resp.status_code == 400
    assert "not both" in response_error(resp)


async def test_render_infra_error_propagates_as_500(manager, monkeypatch):
    # A genuine storage/infra failure is NOT an author error: it must propagate
    # (surfacing as a 500), never be masked as a 400/404.
    async def _boom(text, locales=()):
        raise RuntimeError("redis down")

    monkeypatch.setattr(manager, "render_templated_text", _boom)
    with pytest.raises(RuntimeError, match="redis down"):
        await router.render_template(json_body_stand_in({"text": {"id": "a.j2"}}))


# --- door-level: the REAL ResourceManager behind the route -------------------


@pytest.fixture
def real_manager(monkeypatch, files: MemoryStoredFileOwnership) -> StoredFilesStorage:
    """The route wired to a REAL ResourceManager over a recording in-memory provider.

    The fake manager above stubs ``get_template_schema``, so it can never catch a
    schema-inference failure; this fixture drives the genuine reader and inference path.
    """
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
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    return provider


async def _entry(template_id: str):
    return await router.get_template(json_body_stand_in({"template_id": template_id}))


async def test_get_answers_the_template_entry_shape(real_manager):
    real_manager.stage_stored_file("a.j2", b"Hello {{ name }}", "text/plain")
    resp = await _entry("a.j2")
    assert resp.status_code == 200
    body = response_data(resp)
    assert set(body) == {"kind", "id", "content_type", "size", "content", "schema", "schema_error"}
    assert body["kind"] == "text"
    assert body["content"] == "Hello {{ name }}"
    assert body["schema"]["required"] == ["name"]
    assert body["schema_error"] is None


async def test_get_real_manager_uninferable_template_200_degraded(real_manager):
    """A valid, renderable template that jinja2schema cannot infer reads back 200
    with a degraded schema — not the 500 the op's declared errors forbid."""
    upload = await router.upload_template(json_body_stand_in({"path": "d.j2", "content": "{{ {'a': 1} }}{{ who }}"}))
    assert upload.status_code == 200

    resp = await _entry("d.j2")

    assert resp.status_code == 200
    body = response_data(resp)
    assert body["content"] == "{{ {'a': 1} }}{{ who }}"
    assert body["schema"]["x-tai42-inference"] == "partial"
    assert body["schema"]["properties"] == {"who": {"title": "who"}}


async def test_get_real_manager_inferable_template_200_rich(real_manager):
    """The enricher is untouched for a template jinja2schema understands."""
    await router.upload_template(json_body_stand_in({"path": "r.j2", "content": "{{ name }}"}))

    resp = await _entry("r.j2")

    assert resp.status_code == 200
    schema = response_data(resp)["schema"]
    assert "x-tai42-inference" not in schema
    assert schema["required"] == ["name"]


async def test_get_broken_jinja_serves_the_content_with_the_schema_error(real_manager):
    await router.upload_template(json_body_stand_in({"path": "b.j2", "content": "Hello {{ name }"}))

    resp = await _entry("b.j2")

    assert resp.status_code == 200
    body = response_data(resp)
    assert body["content"] == "Hello {{ name }"
    assert body["schema"] is None
    assert body["schema_error"] == "template error: unexpected '}'"


async def test_get_a_stored_file_whose_object_is_missing_is_404(real_manager):
    real_manager.records.own("gone.j2")
    resp = await _entry("gone.j2")
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "resource 'gone.j2' not found"}


async def test_get_sql_and_javascript_are_text_entries(real_manager):
    real_manager.stage_stored_file("queries/lookup.sql", SQL)
    real_manager.stage_stored_file("app/greet.js", JAVASCRIPT)
    sql = response_data(await _entry("queries/lookup.sql"))
    assert (sql["kind"], sql["content"]) == ("text", SQL.decode())
    assert list(sql["schema"]["properties"]) == ["account_id"]
    script = response_data(await _entry("app/greet.js"))
    assert (script["kind"], script["content"]) == ("text", JAVASCRIPT.decode())


async def test_get_empty_object_is_empty_text(real_manager):
    real_manager.stage_stored_file("empty.j2", b"")
    body = response_data(await _entry("empty.j2"))
    assert (body["kind"], body["content"]) == ("text", "")


async def test_get_pdf_is_a_document_with_a_null_schema(real_manager):
    real_manager.stage_stored_file("docs/notes.pdf", NOTES_PDF, "application/pdf")
    body = response_data(await _entry("docs/notes.pdf"))
    assert body["kind"] == "document"
    assert "Quarterly notes" in body["content"]
    assert body["schema"] is None


async def test_get_refusals_answer_400_with_their_text(real_manager):
    real_manager.stage_stored_file("queries/latin.sql", SQL_LATIN1)
    real_manager.stage_stored_file("docs/locked.pdf", locked_pdf())
    latin = await _entry("queries/latin.sql")
    assert latin.status_code == 400
    assert response_error(latin).startswith("resource 'queries/latin.sql' cannot be loaded: ")
    locked = await _entry("docs/locked.pdf")
    assert (locked.status_code, response_json(locked)) == (
        400,
        {"error": f"resource 'docs/locked.pdf' cannot be loaded: {LOCKED_PDF_MESSAGE}"},
    )


async def test_get_a_csv_with_uneven_rows_is_its_text(real_manager):
    real_manager.stage_stored_file("data/scores.csv", RAGGED_CSV)
    body = response_data(await _entry("data/scores.csv"))
    assert (body["kind"], body["content"]) == ("text", RAGGED_CSV.decode())


@pytest.mark.usefixtures("files_extra_missing")
async def test_get_without_the_files_extra_is_501_while_a_by_id_render_still_renders(real_manager):
    real_manager.stage_stored_file("greet.j2", b"Hello {{ name }}")
    resp = await _entry("greet.j2")
    assert resp.status_code == 501
    assert response_json(resp) == {"error": FILES_INSTALL_LINE, "code": "files-not-configured"}
    render = await router.render_template(json_body_stand_in({"text": {"id": "greet.j2", "kwargs": {"name": "Ada"}}}))
    assert render.status_code == 200
    assert response_data(render)["rendered"] == "Hello Ada"


# --- no storage provider: every template door answers the storage doors' 501 ---

_NO_PROVIDER = "storage needs a storage-provider plugin"


@pytest.fixture
def no_provider(monkeypatch) -> None:
    """The route wired to a REAL ResourceManager and use check with no storage provider registered (dead by default)."""
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    tm = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        held_alone=agent_holders_of,
        stored_uses=StoredFileUses,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    monkeypatch.setattr(templates_ops, "tai42_app", SimpleNamespace(storage=SimpleNamespace(resource_manager=tm)))
    monkeypatch.setattr(instance.app, "_bus", FakeBus())


@pytest.mark.usefixtures("no_provider")
@pytest.mark.parametrize(
    ("handler", "body"),
    [
        ("list_templates", None),
        ("get_template", {"template_id": "a.j2"}),
        ("upload_template", {"path": "a.j2", "content": "hi"}),
        ("delete_template", {"path": "a.j2"}),
        ("delete_template_dir", {"path": "docs"}),
        ("render_template", {"text": {"id": "a.j2"}}),
        ("render_template", {"text": {"content": "{% include 'a.j2' %}"}}),
    ],
)
async def test_without_a_storage_provider_every_template_door_is_the_501(handler, body):
    resp = await getattr(router, handler)(json_body_stand_in(body))
    assert (resp.status_code, response_error(resp)) == (501, _NO_PROVIDER)


@pytest.mark.usefixtures("no_provider")
async def test_without_a_storage_provider_an_inline_render_with_no_stored_reference_still_renders():
    resp = await router.render_template(
        json_body_stand_in({"text": {"content": "Hello {{ name }}", "kwargs": {"name": "Ada"}}})
    )
    assert resp.status_code == 200
    assert response_data(resp)["rendered"] == "Hello Ada"
