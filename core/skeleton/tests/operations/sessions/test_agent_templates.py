"""The agent-template family: versioning, the shared refusals, the limit, the one list, the share, the defaults."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner, Result
from fastmcp.exceptions import ToolError
from starlette.requests import Request
from starlette.responses import Response
from tai42_cli import app as cli_app
from tai42_cli.client import ApiClient
from tai42_cli.context import AppContext
from tai42_contract.agent_kinds import KindCapabilities
from tai42_contract.ownership import OwnerUnboundError, RecordOutOfReachError
from tai42_contract.presets import PRESET_NAME_PATTERN
from tai42_contract.retry import RetryLevel
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.db import locks as db_locks
from tai42_skeleton.interactions.asker_context import session_asker
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    LimitReachedError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    ValidationRejectedError,
)
from tai42_skeleton.operations.limits.effective import EffectiveLimits, LimitValues
from tai42_skeleton.operations.limits.person import NO_PRINCIPAL_ACTS, Person
from tai42_skeleton.operations.limits.usage import usage_of
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.ownership import share_preset
from tai42_skeleton.operations.projection import _make_tool
from tai42_skeleton.operations.sessions import template_ownership as ownership_ops
from tai42_skeleton.operations.sessions import template_reads, template_validation, template_writes
from tai42_skeleton.operations.sessions.default_agent_file import DEFAULT_AGENT_INSTRUCTIONS
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.routers import agents as agents_router
from tai42_skeleton.sessions import kind_registry
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.storage.ownership import FILE_KIND, StoredFileOwnership

from ..._fakes.advisory_locks import FakeAdvisoryLocks
from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.calling_session import CallingTemplate, CallingTurn, stub_calling_template
from ..._fakes.live_principals import every_owner_live
from ..._fakes.local_storage import install_local_storage, install_provider_records
from ..._fakes.ownership_check import set_ownership_gate
from ..._fakes.sandbox_profiles import profile_of, stand_profiles
from ..._fakes.stored_file_ownership import (
    MemoryStoredFileOwnership,
    install_over_staged_records,
    install_stored_file_ownership,
)
from ..._http_requests import json_request
from ..._http_responses import response_data, response_json
from ...versioning.conftest import FakeVersioningPg
from ._kinds import NeutralKind, kind_item

_MANIFEST = {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather", "echo"]}]}


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on; every role reads agents; every owner's standing reads live."""

    async def _readable(tags: Any) -> frozenset[str]:
        return frozenset(tags)

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(check_module, "readable_feature_tags", _readable)
    every_owner_live(monkeypatch)


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Each principal a person of one, its templates limit and environment reach the figures ``limits`` names."""
    figures: dict[str, Any] = {"max_agents": 20, "environment_reach": "custom"}

    async def _effective(principal_id: str) -> EffectiveLimits:
        return EffectiveLimits(
            person=Person(key=principal_id, principal_ids=(principal_id,)),
            values=LimitValues(
                max_open_sessions=5,
                max_agents=figures["max_agents"],
                max_lifetime_seconds=3600,
                network_reach="open",
                environment_reach=figures["environment_reach"],
                share_with_everyone=True,
                max_publications=20,
                max_apps=5,
                max_publication_version_bytes=268435456,
                publish_not_live=False,
            ),
        )

    monkeypatch.setattr(template_writes, "effective_limits", _effective)
    monkeypatch.setattr(template_validation, "effective_limits", _effective)
    return figures


def _agent_document(pg: FakeVersioningPg, name: str) -> dict[str, Any]:
    (document,) = [doc for doc in pg.documents if doc["kind"] == "agent" and doc["name"] == name and doc["is_active"]]
    return document


def _agent_versions(pg: FakeVersioningPg, name: str) -> list[dict[str, Any]]:
    document_id = _agent_document(pg, name)["id"]
    return [version for version in pg.versions if version["document_id"] == document_id]


def _in_app(body: Callable[[], Awaitable[None]], manifest: dict[str, Any] = _MANIFEST) -> None:
    """Run ``body`` in a booted app of ``manifest`` whose installed kinds are the neutral kind alone."""

    async def run() -> None:
        async with instance.app.app_context(Manifest.model_validate(manifest)):
            kind_registry.register_agent_kind(NeutralKind(), kind_item())
            await body()

    asyncio.run(run())


async def _as(principal: str, act: Callable[[], Awaitable[Any]]) -> Any:
    with bound_caller_identity(principal):
        return await act()


def _fields(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"kind": "neutral", "instructions": "be brief"}
    fields.update(over)
    return fields


async def _create(principal: str, name: str, **over: Any) -> dict[str, Any]:
    return await _as(principal, lambda: template_writes.create_agent(name, **_fields(**over)))


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    """The stored files' records: alice's folders, bob's private and shared files beside them."""
    records = install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())
    for resource_id in ("guides/a.md", "guides/sub/b.md", "guidesx/d.md", "notes/n.md"):
        records.own(resource_id, "alice")
    records.own("guides/c.md", "bob")
    records.own("guides/e.md", "bob", visibility="shared", shared_with="*")
    records.own("bobs/x.md", "bob")
    return records


pytestmark = pytest.mark.usefixtures("versioning_pg", "gate_on", "limits", "files")


def test_a_create_is_version_one_owned_by_the_acting_principal_private() -> None:
    async def body() -> None:
        view = await _create(
            "alice", "assistant", tools=["weather", "docs_*"], skills=[{"name": "a", "source": "guides"}]
        )
        assert (view["name"], view["version"], view["kind"]) == ("assistant", 1, "neutral")
        assert (view["owner"], view["visibility"], view["shared_with"], view["enabled"]) == (
            "alice",
            "private",
            None,
            True,
        )
        assert view["tools"] == ["weather", "docs_*"]

    _in_app(body)


def test_a_template_saved_with_no_sandbox_profile_stores_none(versioning_pg: FakeVersioningPg) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        (stored,) = [version["body"] for version in _agent_versions(versioning_pg, "assistant")]
        assert "sandbox_profile" not in stored
        assert "tools" not in stored
        assert (await _as("alice", lambda: template_reads.get_agent("assistant")))["sandbox_profile"] is None

    _in_app(body)


def test_a_new_version_becomes_the_active_one_and_rollback_points_back() -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        view = await _as(
            "alice", lambda: template_writes.save_agent_version("assistant", **_fields(instructions="be thorough"))
        )
        assert (view["version"], view["instructions"]) == (2, "be thorough")
        rolled = await _as("alice", lambda: template_writes.rollback_agent("assistant", 1))
        assert (rolled["version"], rolled["instructions"]) == (1, "be brief")
        versions = await _as("alice", lambda: template_reads.list_agent_versions("assistant"))
        assert [(v["version"], v["is_current"]) for v in versions] == [(1, True), (2, False)]
        second = await _as("alice", lambda: template_reads.get_agent_version("assistant", "2"))
        assert second["body"].instructions == "be thorough"

    _in_app(body)


@pytest.mark.parametrize("retry", list(RetryLevel))
def test_each_save_door_takes_the_body_s_retry_choice(retry: RetryLevel) -> None:
    async def body() -> None:
        checked = await _http_save("validate", {"retry": retry.value})
        assert (checked.status_code, response_data(checked)) == (200, {"valid": True})
        create = json_request("POST", "/api/agents", body={"name": "assistant", **_fields(retry=retry.value)})
        created = await _as("alice", lambda: agents_router.create_agent(create))
        assert (created.status_code, response_data(created)["retry"]) == (200, retry.value)
        await _create("alice", "helper")
        path = "/api/agents/helper/versions"
        version = json_request("POST", path, body=_fields(retry=retry.value), name="helper")
        saved = await _as("alice", lambda: agents_router.save_agent_version(version))
        assert (saved.status_code, response_data(saved)["retry"]) == (200, retry.value)

    _in_app(body)


def test_tags_relabel_a_version_and_leave_its_body() -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        tagged = await _as("alice", lambda: template_writes.set_agent_version_tags("assistant", "1", ["stable"]))
        assert tagged == {"name": "assistant", "version": 1, "tags": ["stable"]}
        (version,) = await _as("alice", lambda: template_reads.list_agent_versions("assistant"))
        assert version["tags"] == ["stable"]
        with pytest.raises(NotFoundError, match=r"^agent assistant has no version 9$"):
            await _as("alice", lambda: template_writes.set_agent_version_tags("assistant", "9", ["x"]))

    _in_app(body)


def test_rename_moves_the_template_and_refuses_a_taken_name(open_sessions: dict[str, int]) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        await _create("alice", "other")
        renamed = await _as("alice", lambda: template_writes.rename_agent("assistant", "helper"))
        assert (renamed["name"], renamed["version"], renamed["owner"]) == ("helper", 1, "alice")
        with pytest.raises(ConflictError, match=r"^agent other already exists$") as refused:
            await _as("alice", lambda: template_writes.rename_agent("helper", "other"))
        assert refused.value.extra == {"field": "new_name"}

    _in_app(body)


@pytest.fixture
def open_sessions(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The sessions not closed of each template, as the sessions store would count them."""
    counts: dict[str, int] = {}

    async def count(agent: str) -> int:
        return counts.get(agent, 0)

    monkeypatch.setattr(template_writes, "count_open_sessions_of_agent", count)
    return counts


def test_a_template_with_open_sessions_is_versioned_but_neither_renamed_nor_deleted(
    open_sessions: dict[str, int],
) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        open_sessions["assistant"] = 2
        with pytest.raises(ConflictError, match=r"^agent assistant has 2 open sessions$"):
            await _as("alice", lambda: template_writes.rename_agent("assistant", "helper"))
        with pytest.raises(ConflictError, match=r"^agent assistant has 2 open sessions$"):
            await _as("alice", lambda: template_writes.delete_agent("assistant"))
        assert (await _as("alice", lambda: template_reads.get_agent("assistant")))["name"] == "assistant"

    _in_app(body)


def test_delete_removes_the_template_from_every_read(open_sessions: dict[str, int]) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        assert await _as("alice", lambda: template_writes.delete_agent("assistant")) == {"name": "assistant"}
        assert (await _as("alice", template_reads.list_agents))["items"] == []
        with pytest.raises(RecordOutOfReachError):
            await _as("alice", lambda: template_reads.get_agent("assistant"))

    _in_app(body)


async def _http_refusal(request: Request, handler: Callable[[Request], Awaitable[Response]]) -> dict[str, Any]:
    response = await _as("alice", lambda: handler(request))
    assert response.status_code == 400
    return response_json(response)


@pytest.mark.parametrize("bad_name", ["a/b", ""])
def test_both_doors_refuse_a_name_outside_the_template_name_rule_with_one_answer(bad_name: str) -> None:
    create = _make_tool(operation_metadata_of(template_writes.create_agent))
    rename = _make_tool(operation_metadata_of(template_writes.rename_agent))
    refusal = f"invalid agent name {bad_name!r}: must match {PRESET_NAME_PATTERN}"

    async def body() -> None:
        create_request = json_request("POST", "/api/agents", body={"name": bad_name, **_fields()})
        assert await _http_refusal(create_request, agents_router.create_agent) == {"error": refusal, "field": "name"}
        with pytest.raises(ToolError, match=f"^{re.escape(refusal)}$"):
            await _as("alice", lambda: create(name=bad_name, **_fields()))
        await _create("alice", "assistant")
        rename_request = json_request(
            "POST", "/api/agents/assistant/rename", body={"new_name": bad_name}, name="assistant"
        )
        assert await _http_refusal(rename_request, agents_router.rename_agent) == {
            "error": refusal,
            "field": "new_name",
        }
        with pytest.raises(ToolError, match=f"^{re.escape(refusal)}$"):
            await _as("alice", lambda: rename(name="assistant", new_name=bad_name))
        assert [row["name"] for row in (await _as("alice", template_reads.list_agents))["items"]] == ["assistant"]

    _in_app(body)


#: Each save door's route: its handler, its path and its path params, and the body members beside the template's.
_HTTP_SAVES = {
    "create": (agents_router.create_agent, "/api/agents", {}, {"name": "second"}),
    "new version": (agents_router.save_agent_version, "/api/agents/assistant/versions", {"name": "assistant"}, {}),
    "validate": (agents_router.validate_agent, "/api/agents/validate", {}, {}),
}


async def _http_save(door: str, over: dict[str, Any]) -> Response:
    handler, path, path_params, beside = _HTTP_SAVES[door]
    request = json_request("POST", path, body={**beside, **_fields(**over)}, **path_params)
    return await _as("alice", lambda: handler(request))


@pytest.mark.parametrize("door", list(_HTTP_SAVES))
@pytest.mark.parametrize(("field", "noun"), [("skills", "skill"), ("kind_folders", "kind folder")])
def test_each_save_door_over_http_pins_a_folder_its_body_gives_as_name_and_source(
    door: str, field: str, noun: str
) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        saved = await _http_save(door, {field: [{"name": "a", "source": "guides"}]})
        assert saved.status_code == 200, response_json(saved)
        if door != "validate":
            assert response_data(saved)[field] == [{"name": "a", "source": "guides", "files": _GUIDES}]
        for files in ([], None):
            refused = await _http_save(door, {field: [{"name": "a", "source": "guides", "files": files}]})
            assert (refused.status_code, response_json(refused)) == (
                400,
                {"error": f"{noun} a: files is the platform's; a save resolves them", "field": field},
            )

    _in_app(body)


@pytest.mark.parametrize("door", list(_HTTP_SAVES))
def test_with_no_storage_provider_each_save_door_pinning_a_recorded_folder_answers_the_provider_501(
    door: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
        refused = await _http_save(door, {"skills": [{"name": "a", "source": "guides"}]})
        assert (refused.status_code, response_json(refused)) == (
            501,
            {"error": "storage needs a storage-provider plugin"},
        )

    _in_app(body)


def test_the_versions_read_and_the_kinds_listing_answer_over_http() -> None:
    async def body() -> None:
        await _create("alice", "assistant", skills=[{"name": "a", "source": "guides"}])
        versions = await _as(
            "alice",
            lambda: agents_router.list_agent_versions(
                json_request("GET", "/api/agents/assistant/versions", name="assistant")
            ),
        )
        assert versions.status_code == 200, response_json(versions)
        (only,) = response_data(versions)
        assert (only["version"], only["body"]["skills"][0]["name"]) == (1, "a")
        kinds = await _as("alice", lambda: agents_router.list_agent_kinds(json_request("GET", "/api/agent-kinds")))
        assert kinds.status_code == 200, response_json(kinds)
        (neutral,) = response_data(kinds)["items"]
        assert neutral["capabilities"] == {"images": True, "structured_output": False, "custom_image": False}

    _in_app(body)


def test_a_template_named_defaults_is_created_and_read_as_its_own_body() -> None:
    async def body() -> None:
        await _create("alice", "defaults", instructions="mine")
        view = await _as("alice", lambda: template_reads.get_agent("defaults"))
        assert (view["name"], view["version"], view["instructions"]) == ("defaults", 1, "mine")

    _in_app(body)


def test_a_create_of_a_taken_name_is_refused() -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        with pytest.raises(ConflictError, match=r"^agent assistant already exists$") as refused:
            await _create("alice", "assistant")
        assert refused.value.extra == {"field": "name"}

    _in_app(body)


@pytest.mark.parametrize(
    ("over", "refusal", "field"),
    [
        ({"kind": "absent"}, "kind absent is not registered", "kind"),
        ({"tools": ["weather", "no_such_tool"]}, "unknown tool no_such_tool", "tools"),
        ({"tools": ["weather", "do*cs"]}, "invalid tools entry 'do*cs': a tool name or a pattern ending in *", "tools"),
        (
            {"skills": [{"name": "a/b", "source": "guides"}]},
            "invalid skill name 'a/b': must be one path segment",
            "skills",
        ),
        ({"skills": [{"name": "", "source": "guides"}]}, "invalid skill name '': must be one path segment", "skills"),
        (
            {"skills": [{"name": "a", "source": "guides"}, {"name": "a", "source": "notes"}]},
            "skill a is named twice",
            "skills",
        ),
        (
            {"skills": [{"name": "a", "source": "guides", "files": ["guides/a.md"]}]},
            "skill a: files is the platform's; a save resolves them",
            "skills",
        ),
        (
            {"skills": [{"name": "a", "source": "guides", "files": None}]},
            "skill a: files is the platform's; a save resolves them",
            "skills",
        ),
        ({"skills": [{"name": "a", "source": "empty"}]}, "skill a: no stored file under empty", "skills"),
        ({"skills": [{"name": "a", "source": "bobs"}]}, "skill a: no stored file under bobs", "skills"),
        (
            {"kind_folders": [{"name": "a/b", "source": "guides"}]},
            "invalid kind folder name 'a/b': must be one path segment",
            "kind_folders",
        ),
        (
            {"kind_folders": [{"name": "..", "source": "guides"}]},
            "invalid kind folder name '..': must be one path segment",
            "kind_folders",
        ),
        (
            {"kind_folders": [{"name": "a", "source": "guides"}, {"name": "a", "source": "notes"}]},
            "kind folder a is named twice",
            "kind_folders",
        ),
        (
            {"kind_folders": [{"name": "a", "source": "guides", "files": []}]},
            "kind folder a: files is the platform's; a save resolves them",
            "kind_folders",
        ),
        (
            {"kind_folders": [{"name": "a", "source": "guides", "files": None}]},
            "kind folder a: files is the platform's; a save resolves them",
            "kind_folders",
        ),
        (
            {"kind_folders": [{"name": "a", "source": "empty"}]},
            "kind folder a: no stored file under empty",
            "kind_folders",
        ),
        (
            {"kind_folders": [{"name": "a", "source": "bobs"}]},
            "kind folder a: no stored file under bobs",
            "kind_folders",
        ),
        ({"skills": [{"name": "a"}]}, "skill a: give exactly one of source or item", "skills"),
        (
            {"skills": [{"name": "a", "source": "guides", "item": "helper"}]},
            "skill a: source is the platform's for an installed skill; a save resolves it",
            "skills",
        ),
        (
            {"skills": [{"name": "a", "source": "guides", "version": "1.0.0"}]},
            "skill a: version is the platform's; a save resolves it",
            "skills",
        ),
        (
            {"skills": [{"name": "a", "item": "helper", "version": "1.0.0"}]},
            "skill a: version is the platform's; a save resolves it",
            "skills",
        ),
        (
            {"skills": [{"name": "a", "item": "helper", "files": []}]},
            "skill a: files is the platform's; a save resolves them",
            "skills",
        ),
        ({"skills": [{"name": "a", "item": "absent"}]}, "skill a: skill absent is not installed", "skills"),
        (
            {"kind_folders": [{"name": "a", "item": "helper"}]},
            "kind folder a: item is not taken: a kind folder is a stored folder",
            "kind_folders",
        ),
        (
            {"kind_folders": [{"name": "a", "source": "guides", "item": "helper"}]},
            "kind folder a: item is not taken: a kind folder is a stored folder",
            "kind_folders",
        ),
        (
            {"kind_folders": [{"name": "a", "source": "guides", "version": "1.0.0"}]},
            "kind folder a: version is not taken: a kind folder is a stored folder",
            "kind_folders",
        ),
        (
            {"kind_folders": [{"name": "a"}]},
            "kind folder a: source is not given: a kind folder is a stored folder",
            "kind_folders",
        ),
        ({"kind_settings": {"depth": "deep"}}, "kind_settings is not valid for kind neutral: depth:", "kind_settings"),
        (
            {"kind_settings": {"docs": {"name": "d", "source": "guides"}}},
            "kind_settings is not valid for kind neutral: Extra inputs are not permitted",
            "kind_settings",
        ),
    ],
)
def test_the_create_the_new_version_and_the_validate_share_each_refusal(
    over: dict[str, Any], refusal: str, field: str
) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        acts = [
            lambda: template_writes.create_agent("second", **_fields(**over)),
            lambda: template_writes.save_agent_version("assistant", **_fields(**over)),
            lambda: template_writes.validate_agent(**_fields(**over)),
        ]
        for act in acts:
            with pytest.raises(BadRequestError) as refused:
                await _as("alice", act)
            assert str(refused.value).startswith(refusal)
            assert refused.value.extra == {"field": field}
        assert [row["name"] for row in (await _as("alice", template_reads.list_agents))["items"]] == ["assistant"]

    _in_app(body)


def test_a_named_tool_out_of_the_saver_s_reach_is_refused_as_an_unknown_one_at_each_save_door() -> None:
    async def body() -> None:
        await _as("bob", lambda: create_preset("lookup", "echo", "d", {}, [], None))
        await _create("alice", "assistant")
        named = _fields(tools=["weather", "lookup"])
        acts = [
            lambda: template_writes.create_agent("second", **named),
            lambda: template_writes.save_agent_version("assistant", **named),
            lambda: template_writes.validate_agent(**named),
        ]
        for act in acts:
            with pytest.raises(BadRequestError, match=r"^unknown tool lookup$") as refused:
                await _as("alice", act)
            assert refused.value.extra == {"field": "tools"}
        await _as("bob", lambda: share_preset("lookup", ["alice"]))
        for act in acts:
            await _as("alice", act)

    _in_app(body)


def test_a_body_the_model_refuses_is_a_422_naming_each_field_path() -> None:
    async def body() -> None:
        with pytest.raises(ValidationRejectedError) as refused:
            await _create("alice", "assistant", environment={"secret-key": 5}, skills=[3])
        assert str(refused.value) == (
            "invalid agent: environment: Extra inputs are not permitted; "
            "skills.0: Input should be a valid dictionary or instance of StoredFolder"
        )

    _in_app(body)


@pytest.mark.parametrize("door", list(_HTTP_SAVES))
def test_each_save_door_takes_a_template_s_own_retention_and_refuses_one_that_is_not_positive(door: str) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        saved = await _http_save(door, {"retention_seconds": 60})
        assert saved.status_code == 200, response_json(saved)
        if door != "validate":
            assert response_data(saved)["retention_seconds"] == 60
        refused = await _http_save(door, {"retention_seconds": 0})
        assert refused.status_code == 422
        assert response_json(refused)["fields"] == [{"loc": ["retention_seconds"], "type": "greater_than"}]

    _in_app(body)


def test_a_template_saved_with_no_retention_stores_none(versioning_pg: FakeVersioningPg) -> None:
    async def body() -> None:
        view = await _create("alice", "assistant")
        (stored,) = [version["body"] for version in _agent_versions(versioning_pg, "assistant")]
        assert "retention_seconds" not in stored
        assert view["retention_seconds"] is None

    _in_app(body)


def test_a_pattern_may_match_no_tool() -> None:
    async def body() -> None:
        assert await _as("alice", lambda: template_writes.validate_agent(**_fields(tools=["nothing_*"]))) == {
            "valid": True
        }

    _in_app(body)


@pytest.fixture
def profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alice's profiles, one disabled, and bob's, one of them shared with alice; every role reads them."""

    async def readable(_principal: str, tags: Any) -> frozenset[str]:
        return frozenset(tags)

    monkeypatch.setattr(check_module, "principal_readable_feature_tags", readable)
    stand_profiles(
        monkeypatch,
        profile_of("small", owner="alice"),
        profile_of("off", owner="alice", enabled=False),
        profile_of("theirs", owner="bob"),
        profile_of("lent", owner="bob", visibility="shared", shared_with=["alice"]),
    )


@pytest.mark.usefixtures("profiles")
@pytest.mark.parametrize("door", list(_HTTP_SAVES))
@pytest.mark.parametrize(
    ("named", "refusal"),
    [
        ("theirs", "sandbox_profile theirs is not yours or does not exist"),
        ("old", "sandbox_profile old is not yours or does not exist"),
        ("off", "sandbox profile off is disabled"),
    ],
)
def test_each_save_door_refuses_a_sandbox_profile_the_owner_may_not_use(door: str, named: str, refusal: str) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        refused = await _http_save(door, {"sandbox_profile": named})
        assert (refused.status_code, response_json(refused)) == (400, {"error": refusal, "field": "sandbox_profile"})

    _in_app(body)


@pytest.mark.usefixtures("profiles")
@pytest.mark.parametrize("door", list(_HTTP_SAVES))
@pytest.mark.parametrize("named", ["small", "lent", "default"])
def test_each_save_door_takes_a_sandbox_profile_in_the_owner_s_reach(door: str, named: str) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        saved = await _http_save(door, {"sandbox_profile": named})
        assert saved.status_code == 200, response_json(saved)
        if door != "validate":
            assert response_data(saved)["sandbox_profile"] == named

    _in_app(body)


@pytest.mark.usefixtures("profiles")
def test_a_draft_naming_a_sandbox_profile_is_not_validated_with_no_principal_acting() -> None:
    async def body() -> None:
        with pytest.raises(OwnerUnboundError):
            await template_writes.validate_agent(**_fields(sandbox_profile="small"))

    _in_app(body)


_BASE_REACH_REFUSAL = "your environment reach is the base image only; packages or an image are not yours to set"
_LISTED_IMAGE = "registry.example/tools@sha256:" + "a" * 64


def _allow_images(monkeypatch: pytest.MonkeyPatch, images: list[str]) -> None:
    monkeypatch.setenv("TAI_SANDBOX_IMAGES", json.dumps(images))
    reset_all_settings()


def _save_doors(over: dict[str, Any]) -> list[Callable[[], Awaitable[Any]]]:
    return [
        lambda: template_writes.create_agent("second", **_fields(**over)),
        lambda: template_writes.save_agent_version("assistant", **_fields(**over)),
        lambda: template_writes.validate_agent(**_fields(**over)),
    ]


def _register_imaging_kind() -> NeutralKind:
    """Register, beside the neutral kind, a kind named ``imaging`` that takes a custom image."""
    imaging = NeutralKind("imaging", capabilities=KindCapabilities(custom_image=True))
    kind_registry.register_agent_kind(imaging, kind_item("imaging"))
    return imaging


async def _active_version(name: str) -> int:
    return (await _as("alice", lambda: template_reads.get_agent(name)))["version"]


@pytest.mark.parametrize("environment", [{"packages": {"pip": ["x"]}}, {"image": _LISTED_IMAGE}])
def test_at_the_base_reach_each_save_door_refuses_an_environment_that_sets_anything(
    environment: dict[str, Any], limits: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_images(monkeypatch, [_LISTED_IMAGE])

    async def body() -> None:
        _register_imaging_kind()
        await _create("alice", "assistant")
        limits["environment_reach"] = "base"
        for act in _save_doors({"kind": "imaging", "environment": environment}):
            with pytest.raises(BadRequestError, match=f"^{re.escape(_BASE_REACH_REFUSAL)}$") as refused:
                await _as("alice", act)
            assert refused.value.extra == {"field": "environment"}
        assert await _active_version("assistant") == 1

    _in_app(body)


@pytest.mark.parametrize("environment", [{}, {"packages": {"apt": [], "pip": [], "npm": []}}])
def test_at_the_base_reach_each_save_door_passes_an_environment_that_sets_nothing(
    environment: dict[str, Any], limits: dict[str, Any]
) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        limits["environment_reach"] = "base"
        for act in _save_doors({"environment": environment}):
            await _as("alice", act)
        assert await _active_version("assistant") == 2

    _in_app(body)


@pytest.mark.parametrize(
    ("images", "allowed"),
    [([_LISTED_IMAGE, "registry.example/other:2"], f"{_LISTED_IMAGE}, registry.example/other:2"), ([], "none is set")],
)
def test_at_the_custom_reach_an_image_outside_the_deployment_s_images_is_refused_naming_them(
    images: list[str], allowed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_images(monkeypatch, images)
    refusal = f"image registry.example/unlisted:1 is not one of the deployment's allowed images ({allowed})"

    async def body() -> None:
        _register_imaging_kind()
        await _create("alice", "assistant")
        for act in _save_doors({"kind": "imaging", "environment": {"image": "registry.example/unlisted:1"}}):
            with pytest.raises(BadRequestError, match=f"^{re.escape(refusal)}$") as refused:
                await _as("alice", act)
            assert refused.value.extra == {"field": "environment"}

    _in_app(body)


def test_at_the_custom_reach_a_listed_image_and_packages_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_images(monkeypatch, [_LISTED_IMAGE])

    async def body() -> None:
        _register_imaging_kind()
        await _create("alice", "assistant")
        environment = {"image": _LISTED_IMAGE, "packages": {"pip": ["x"]}}
        for act in _save_doors({"kind": "imaging", "environment": environment}):
            await _as("alice", act)
        assert (await _as("alice", lambda: template_reads.get_agent("assistant")))["environment"] == {
            "image": _LISTED_IMAGE,
            "packages": {"apt": [], "pip": ["x"], "npm": []},
        }

    _in_app(body)


def test_a_rollback_to_a_version_the_person_may_not_set_now_is_refused_and_one_to_a_plain_version_passes(
    limits: dict[str, Any],
) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        packaged = _fields(environment={"packages": {"pip": ["x"]}})
        await _as("alice", lambda: template_writes.save_agent_version("assistant", **packaged))
        await _as("alice", lambda: template_writes.save_agent_version("assistant", **_fields()))
        limits["environment_reach"] = "base"
        with pytest.raises(BadRequestError, match=f"^{re.escape(_BASE_REACH_REFUSAL)}$") as refused:
            await _as("alice", lambda: template_writes.rollback_agent("assistant", 2))
        assert refused.value.extra == {"field": "environment"}
        assert await _active_version("assistant") == 3
        rolled = await _as("alice", lambda: template_writes.rollback_agent("assistant", 1))
        assert rolled["version"] == 1

    _in_app(body)


def test_a_rollback_to_a_version_whose_image_is_no_longer_listed_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_images(monkeypatch, [_LISTED_IMAGE])

    async def body() -> None:
        _register_imaging_kind()
        await _create("alice", "assistant", kind="imaging", environment={"image": _LISTED_IMAGE})
        await _as("alice", lambda: template_writes.save_agent_version("assistant", **_fields()))
        _allow_images(monkeypatch, [])
        refusal = f"image {_LISTED_IMAGE} is not one of the deployment's allowed images (none is set)"
        with pytest.raises(BadRequestError, match=f"^{re.escape(refusal)}$") as refused:
            await _as("alice", lambda: template_writes.rollback_agent("assistant", 1))
        assert refused.value.extra == {"field": "environment"}
        assert await _active_version("assistant") == 2

    _in_app(body)


def test_each_save_door_refuses_an_image_for_a_kind_that_takes_no_custom_image(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_images(monkeypatch, [_LISTED_IMAGE])

    async def body() -> None:
        await _create("alice", "assistant")
        for act in _save_doors({"environment": {"image": _LISTED_IMAGE}}):
            with pytest.raises(BadRequestError, match=r"^kind neutral takes no custom image$") as refused:
                await _as("alice", act)
            assert refused.value.extra == {"field": "environment"}
        assert await _active_version("assistant") == 1

    _in_app(body)


def test_a_rollback_to_a_version_whose_image_its_kind_no_longer_takes_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_images(monkeypatch, [_LISTED_IMAGE])

    async def body() -> None:
        imaging = _register_imaging_kind()
        await _create("alice", "assistant", kind="imaging", environment={"image": _LISTED_IMAGE})
        await _as("alice", lambda: template_writes.save_agent_version("assistant", **_fields(kind="imaging")))
        imaging.capabilities = KindCapabilities()
        with pytest.raises(BadRequestError, match=r"^kind imaging takes no custom image$") as refused:
            await _as("alice", lambda: template_writes.rollback_agent("assistant", 1))
        assert refused.value.extra == {"field": "environment"}
        assert await _active_version("assistant") == 2

    _in_app(body)


def test_a_rollback_to_an_unknown_version_is_not_found() -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        with pytest.raises(NotFoundError, match=r"^agent assistant has no version 9$"):
            await _as("alice", lambda: template_writes.rollback_agent("assistant", 9))

    _in_app(body)


def test_a_validate_with_no_principal_acting_fails_on_an_environment_that_sets_anything() -> None:
    async def body() -> None:
        with pytest.raises(OperationFailedError, match=f"^{re.escape(NO_PRINCIPAL_ACTS)}$"):
            await template_writes.validate_agent(**_fields(environment={"packages": {"npm": ["x"]}}))
        assert await template_writes.validate_agent(**_fields()) == {"valid": True}

    _in_app(body)


@pytest.mark.parametrize("door", list(_HTTP_SAVES))
def test_each_save_door_over_http_answers_the_base_reach_refusal_naming_environment(
    door: str, limits: dict[str, Any]
) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        limits["environment_reach"] = "base"
        refused = await _http_save(door, {"environment": {"packages": {"pip": ["x"]}}})
        assert (refused.status_code, response_json(refused)) == (
            400,
            {"error": _BASE_REACH_REFUSAL, "field": "environment"},
        )

    _in_app(body)


def test_the_rollback_over_http_answers_the_base_reach_refusal_naming_environment(limits: dict[str, Any]) -> None:
    async def body() -> None:
        await _create("alice", "assistant", environment={"packages": {"pip": ["x"]}})
        await _as("alice", lambda: template_writes.save_agent_version("assistant", **_fields()))
        limits["environment_reach"] = "base"
        request = json_request("POST", "/api/agents/assistant/rollback", body={"version": 1}, name="assistant")
        assert await _http_refusal(request, agents_router.rollback_agent) == {
            "error": _BASE_REACH_REFUSAL,
            "field": "environment",
        }
        assert await _active_version("assistant") == 2

    _in_app(body)


def test_the_create_past_the_templates_limit_is_refused_429(limits: dict[str, Any]) -> None:
    limits["max_agents"] = 2

    async def body() -> None:
        await _create("alice", "one")
        await _create("alice", "two")
        with pytest.raises(LimitReachedError, match=r"^you have 2 agents; the limit is 2\.$") as refused:
            await _create("alice", "three")
        assert refused.value.status == 429
        await _create("bob", "three")
        assert await usage_of("max_agents", ("alice",)) == 2

    _in_app(body)


def test_two_creates_of_one_person_at_the_last_slot_admit_one(
    limits: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    limits["max_agents"] = 1
    locks = FakeAdvisoryLocks()
    monkeypatch.setattr(db_locks, "pinned_connection", locks.pinned_connection)
    count = template_writes.count_owned_templates

    async def count_then_yield(principal_ids: Sequence[str]) -> int:
        used = await count(principal_ids)
        # Hand the loop to the other create between this count and this insert: only the lock keeps it out.
        for _ in range(5):
            await asyncio.sleep(0)
        return used

    monkeypatch.setattr(template_writes, "count_owned_templates", count_then_yield)

    async def body() -> None:
        outcomes = await asyncio.gather(_create("alice", "first"), _create("alice", "second"), return_exceptions=True)
        assert sorted(type(outcome).__name__ for outcome in outcomes) == ["LimitReachedError", "dict"]
        assert locks.contended.is_set()
        assert await usage_of("max_agents", ("alice",)) == 1

    _in_app(body)


def test_the_one_list_is_the_callers_reach_with_each_entry_s_fields() -> None:
    async def body() -> None:
        await _create("alice", "mine")
        await _create("bob", "theirs")
        await _create("bob", "published")
        await _as("bob", lambda: ownership_ops.share_agent("published", "*"))
        await _as("bob", lambda: template_writes.save_agent_version("published", **_fields(instructions="v2")))
        listing = await _as("alice", template_reads.list_agents)
        assert listing["total"] == 2
        by_name = {row["name"]: row for row in listing["items"]}
        assert set(by_name) == {"mine", "published"}
        assert by_name["published"] == {
            "name": "published",
            "kind": "neutral",
            "version": 2,
            "owner": "bob",
            "visibility": "shared",
            "shared_with": "*",
            "enabled": True,
        }

    _in_app(body)


def test_the_one_list_names_the_active_version_and_its_kind_after_a_rollback() -> None:
    async def body() -> None:
        kind_registry.register_agent_kind(NeutralKind("other"), kind_item("other"))
        await _create("alice", "assistant")
        await _as("alice", lambda: template_writes.save_agent_version("assistant", **_fields(kind="other")))
        await _as("alice", lambda: template_writes.rollback_agent("assistant", 1))
        (row,) = (await _as("alice", template_reads.list_agents))["items"]
        assert (row["version"], row["kind"]) == (1, "neutral")

    _in_app(body)


def test_a_private_template_is_out_of_another_principal_s_reach_for_every_act() -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        refused = [
            lambda: template_reads.get_agent("assistant"),
            lambda: template_reads.list_agent_versions("assistant"),
            lambda: template_reads.get_agent_version("assistant", "1"),
            lambda: template_writes.save_agent_version("assistant", **_fields()),
            lambda: template_writes.rollback_agent("assistant", 1),
            lambda: template_writes.set_agent_version_tags("assistant", "1", ["x"]),
            lambda: template_writes.rename_agent("assistant", "mine"),
            lambda: template_writes.delete_agent("assistant"),
            lambda: ownership_ops.share_agent("assistant", "*"),
            lambda: ownership_ops.unshare_agent("assistant"),
        ]
        for act in refused:
            with pytest.raises(RecordOutOfReachError, match=r"^agent assistant is not yours or does not exist$"):
                await _as("bob", act)

    _in_app(body)


def test_a_shared_template_is_readable_by_its_sharee_and_writable_by_its_owner_alone() -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        shared = await _as("alice", lambda: ownership_ops.share_agent("assistant", ["bob"]))
        assert (shared.visibility, shared.shared_with) == ("shared", ["bob"])
        assert (await _as("bob", lambda: template_reads.get_agent("assistant")))["owner"] == "alice"
        with pytest.raises(RecordOutOfReachError):
            await _as("bob", lambda: template_writes.delete_agent("assistant"))
        unshared = await _as("alice", lambda: ownership_ops.unshare_agent("assistant"))
        assert unshared.visibility == "private"

    _in_app(body)


def test_the_registration_reads_the_templates_named_alone(versioning_pg: FakeVersioningPg) -> None:
    async def body() -> None:
        for name in ("assistant", "planner"):
            await _create("alice", name)
        registration = instance.app.ownership.registration("agents")
        ((name, record),) = await registration.records_named(["planner", "absent"])
        assert (name, record.owner) == ("planner", "alice")

    _in_app(body)


def test_the_registration_removes_an_owner_s_templates_and_leaves_the_others(open_sessions: dict[str, int]) -> None:
    async def body() -> None:
        for principal, name in (("alice", "assistant"), ("bob", "planner"), ("alice", "writer")):
            await _create(principal, name)
        open_sessions["assistant"] = 1
        registration = instance.app.ownership.registration("agents")
        assert registration.share_route == "/api/agents/{name}/share"
        assert registration.remove_with_owner is not None
        assert await registration.remove_with_owner("alice", ["assistant", "planner", "writer"]) == [
            "assistant",
            "writer",
        ]
        assert [name for name, _ in await agent_template_store().list_ownership()] == ["planner"]
        assert await registration.remove_with_owner("alice", ["assistant", "planner"]) == ["assistant"]

    _in_app(body)


def test_the_defaults_answer_the_default_tools_and_the_default_agent_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["docs_*"]')
    from tai42_kit.sessions import agent_template_defaults

    agent_template_defaults.cache_clear()

    async def body() -> None:
        defaults = await template_reads.get_agent_defaults()
        assert defaults == {"tools": ["docs_*"], "instructions": DEFAULT_AGENT_INSTRUCTIONS}
        first, second = DEFAULT_AGENT_INSTRUCTIONS.splitlines()[:2]
        assert first.startswith("Never write a secret into the workspace")
        assert second.startswith("When you need to know how this platform works")

    _in_app(body)
    agent_template_defaults.cache_clear()


def test_the_templates_count_is_registered_for_the_limits_read() -> None:
    async def body() -> None:
        await _create("alice", "one")
        await _create("bob", "two")
        assert await usage_of("max_agents", ("alice", "bob")) == 2

    _in_app(body)


def test_a_store_less_deployment_lists_none_and_refuses_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    monkeypatch.setattr(template_reads, "component_store_configured", lambda _component: False)
    monkeypatch.setattr(ownership_ops, "component_store_configured", lambda _component: False)
    monkeypatch.setattr(
        "tai42_skeleton.operations.versioning_gate.component_store_configured", lambda _component: False
    )

    async def body() -> None:
        assert await _as("alice", template_reads.list_agents) == {"items": [], "total": 0}
        assert await usage_of("max_agents", ("alice",)) == 0
        with pytest.raises(NotSupportedError):
            await _create("alice", "assistant")

    _in_app(body)


def test_a_stored_body_that_does_not_parse_is_loud(versioning_pg: FakeVersioningPg) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        _agent_versions(versioning_pg, "assistant")[0]["body"]["persona"] = "x"
        with pytest.raises(ValueError, match="Extra inputs"):
            await agent_template_store().active("assistant")

    _in_app(body)


def test_an_unknown_name_is_out_of_reach(versioning_pg: FakeVersioningPg) -> None:
    async def body() -> None:
        with pytest.raises(RecordOutOfReachError, match=r"^agent nobody is not yours or does not exist$"):
            await _as("alice", lambda: template_reads.get_agent("nobody"))

    _in_app(body)


def test_the_one_list_raises_where_a_stored_ownership_does_not_parse(versioning_pg: FakeVersioningPg) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        _agent_document(versioning_pg, "assistant")["ownership"] = {"owner": ""}
        with pytest.raises(ValueError, match="owner"):
            await _as("alice", template_reads.list_agents)

    _in_app(body)


@pytest.fixture
def calling_session(monkeypatch: pytest.MonkeyPatch) -> CallingTemplate:
    """The calling session's template, read at its record's version 1."""
    return stub_calling_template(monkeypatch, ["weather"], version=1)


@pytest.mark.parametrize("tools", [["weather"], ["weat*"], []])
def test_a_session_s_turn_creates_and_versions_a_template_within_its_reach(
    calling_session: CallingTemplate, tools: list[str]
) -> None:
    async def body() -> None:
        with session_asker(CallingTurn()):
            await _create("alice", "child", tools=tools)
            await _as("alice", lambda: template_writes.save_agent_version("child", **_fields(tools=tools)))
        assert [row["name"] for row in (await _as("alice", template_reads.list_agents))["items"]] == ["child"]

    _in_app(body)


@pytest.mark.parametrize(
    ("calling_tools", "tools", "refusal"),
    [
        (["weather"], ["weather", "echo"], "tool echo is not in the calling session's reach"),
        (["weather"], "all-readable", "all-readable is wider than the calling session's reach"),
        (["weather", "echo"], "all-readable", "all-readable is wider than the calling session's reach"),
    ],
)
def test_a_session_s_turn_is_refused_a_template_beyond_its_reach_at_the_create_the_version_and_the_validate(
    calling_session: CallingTemplate,
    versioning_pg: FakeVersioningPg,
    calling_tools: list[str],
    tools: Any,
    refusal: str,
) -> None:
    calling_session.tools = calling_tools

    async def body() -> None:
        await _create("alice", "child", tools=["weather"])
        with session_asker(CallingTurn()):
            for act in (
                lambda: template_writes.create_agent("second", **_fields(tools=tools)),
                lambda: template_writes.save_agent_version("child", **_fields(tools=tools)),
                lambda: template_writes.validate_agent(**_fields(tools=tools)),
            ):
                with pytest.raises(BadRequestError) as refused:
                    await _as("alice", act)
                assert str(refused.value) == refusal
        assert [row["name"] for row in (await _as("alice", template_reads.list_agents))["items"]] == ["child"]
        assert len(_agent_versions(versioning_pg, "child")) == 1

    _in_app(body)


def test_all_readable_under_an_all_readable_calling_session_and_any_body_from_a_run_that_is_no_session_are_created(
    calling_session: CallingTemplate,
) -> None:
    calling_session.tools = "all-readable"

    async def body() -> None:
        with session_asker(CallingTurn()):
            await _create("alice", "child", tools="all-readable")
        await _create("alice", "outside", tools="all-readable")

    _in_app(body)


_GUIDES = ["guides/a.md", "guides/e.md", "guides/sub/b.md"]


def test_a_save_pins_each_folder_s_files_the_saver_reads_and_a_read_returns_them(
    versioning_pg: FakeVersioningPg,
) -> None:
    async def body() -> None:
        view = await _create(
            "alice",
            "assistant",
            skills=[{"name": "guide", "source": "guides"}],
            kind_folders=[{"name": "guide", "source": "notes"}, {"name": "d", "source": "guidesx"}],
        )
        assert view["skills"] == [{"name": "guide", "source": "guides", "files": _GUIDES}]
        assert view["kind_folders"] == [
            {"name": "guide", "source": "notes", "files": ["notes/n.md"]},
            {"name": "d", "source": "guidesx", "files": ["guidesx/d.md"]},
        ]
        (stored,) = [version["body"] for version in _agent_versions(versioning_pg, "assistant")]
        assert stored["skills"] == view["skills"]
        assert stored["kind_folders"] == view["kind_folders"]

    _in_app(body)


def test_a_file_put_under_a_folder_later_reaches_the_next_version_alone(files: MemoryStoredFileOwnership) -> None:
    async def body() -> None:
        await _create("alice", "assistant", skills=[{"name": "guide", "source": "guides"}])
        files.own("guides/later.md", "alice")
        assert (await _as("alice", lambda: template_reads.get_agent("assistant")))["skills"][0]["files"] == _GUIDES
        second = await _as(
            "alice",
            lambda: template_writes.save_agent_version(
                "assistant", **_fields(skills=[{"name": "guide", "source": "guides"}])
            ),
        )
        assert second["skills"][0]["files"] == ["guides/a.md", "guides/e.md", "guides/later.md", "guides/sub/b.md"]

    _in_app(body)


def test_the_validate_resolves_the_folders_and_writes_nothing(versioning_pg: FakeVersioningPg) -> None:
    async def body() -> None:
        validated = await _as(
            "alice", lambda: template_writes.validate_agent(**_fields(skills=[{"name": "guide", "source": "guides"}]))
        )
        assert validated == {"valid": True}
        assert not [doc for doc in versioning_pg.documents if doc["kind"] == "agent"]

    _in_app(body)


@pytest.mark.parametrize("kind_settings", [{}, {"depth": 2}, {"depth": "2"}])
def test_a_save_stores_kind_settings_as_the_body_gave_them_once_the_kind_s_schema_accepts_them(
    versioning_pg: FakeVersioningPg, kind_settings: dict[str, Any]
) -> None:
    async def body() -> None:
        view = await _create("alice", "assistant", kind_settings=kind_settings)
        assert view["kind_settings"] == kind_settings
        (stored,) = [version["body"] for version in _agent_versions(versioning_pg, "assistant")]
        assert stored["kind_settings"] == kind_settings

    _in_app(body)


class _RecordingFileOwnership(MemoryStoredFileOwnership):
    """The stored files' records, keeping each prefix a listing read."""

    def __init__(self) -> None:
        super().__init__()
        self.listed: list[str] = []

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        self.listed.append(prefix)
        return await super().read_under(prefix)


@pytest.mark.parametrize(
    "source", ["/notes", "notes/", "notes//", "a\x00b", "a\\b", "./notes", "notes/./n", "x/../notes"]
)
def test_a_source_that_is_no_store_key_has_no_stored_file_under_it_and_no_store_is_asked(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, source: str
) -> None:
    recording = install_over_staged_records(monkeypatch, _RecordingFileOwnership(), files)

    async def body() -> None:
        cases = [
            ({"skills": [{"name": "s", "source": source}]}, "skill s", "skills"),
            ({"kind_folders": [{"name": "n", "source": source}]}, "kind folder n", "kind_folders"),
        ]
        for over, label, field in cases:
            with pytest.raises(BadRequestError) as refused:
                await _as("alice", lambda over=over: template_writes.validate_agent(**_fields(**over)))
            assert str(refused.value) == f"{label}: no stored file under {source}"
            assert refused.value.extra == {"field": field}
        assert recording.listed == []

    _in_app(body)


def test_a_canonical_source_lists_the_source_and_one_slash(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    recording = install_over_staged_records(monkeypatch, _RecordingFileOwnership(), files)

    async def body() -> None:
        view = await _create("alice", "assistant", skills=[{"name": "guide", "source": "guides"}])
        assert view["skills"] == [{"name": "guide", "source": "guides", "files": _GUIDES}]
        assert recording.listed == ["guides/"]

    _in_app(body)


@pytest.mark.parametrize("source", ["x/../../../etc", "../guides", "."])
def test_a_source_at_or_above_the_storage_root_has_no_stored_file_under_it_on_the_provider_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    install_local_storage(monkeypatch, tmp_path)
    install_provider_records(monkeypatch)

    async def body() -> None:
        acts = [
            lambda: template_writes.create_agent("assistant", **_fields(skills=[{"name": "s", "source": source}])),
            lambda: template_writes.validate_agent(**_fields(skills=[{"name": "s", "source": source}])),
        ]
        for act in acts:
            with pytest.raises(BadRequestError) as refused:
                await _as("alice", act)
            assert str(refused.value) == f"skill s: no stored file under {source}"
            assert refused.value.extra == {"field": "skills"}

    _in_app(body)


_INSTALLED_SKILLS_MANIFEST = {
    **_MANIFEST,
    "skills": [
        {"name": "helper", "version": "1.0.0", "description": "Helps."},
        {"name": "bare", "version": "2.0.0", "description": "Lists no folder."},
    ],
}
_HELPER_FILES = [".tai42-skills/helper/1.0.0/SKILL.md", ".tai42-skills/helper/1.0.0/ref/a.md"]


@pytest.fixture
def installed_skill_files(files: MemoryStoredFileOwnership) -> MemoryStoredFileOwnership:
    """The skill ``helper``'s files at its installed and an older version: the deployment's, shared with ``*``."""
    for resource_id in (*_HELPER_FILES, ".tai42-skills/helper/0.9.0/SKILL.md"):
        files.own(resource_id, "deployment", visibility="shared", shared_with="*")
    return files


@pytest.mark.usefixtures("installed_skill_files")
def test_a_save_resolves_an_installed_skill_s_version_source_and_files_from_the_manifest_s_entry(
    versioning_pg: FakeVersioningPg,
) -> None:
    async def body() -> None:
        view = await _create(
            "alice",
            "assistant",
            skills=[{"name": "help", "item": "helper"}, {"name": "guide", "source": "guides"}],
        )
        assert view["skills"] == [
            {
                "name": "help",
                "item": "helper",
                "version": "1.0.0",
                "source": ".tai42-skills/helper/1.0.0",
                "files": _HELPER_FILES,
            },
            {"name": "guide", "source": "guides", "files": _GUIDES},
        ]
        (stored,) = [version["body"] for version in _agent_versions(versioning_pg, "assistant")]
        assert stored["skills"] == view["skills"]
        assert await _as(
            "alice", lambda: template_writes.validate_agent(**_fields(skills=[{"name": "help", "item": "helper"}]))
        ) == {"valid": True}

    _in_app(body, _INSTALLED_SKILLS_MANIFEST)


@pytest.mark.usefixtures("installed_skill_files")
def test_an_installed_skill_s_folder_is_refused_to_a_saver_whose_role_does_not_read_stored_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _reads_all_but_storage(tags: Any) -> frozenset[str]:
        return frozenset(tags) - {FILE_KIND.feature}

    monkeypatch.setattr(check_module, "readable_feature_tags", _reads_all_but_storage)

    async def body() -> None:
        acts = [
            lambda: template_writes.create_agent("assistant", **_fields(skills=[{"name": "help", "item": "helper"}])),
            lambda: template_writes.validate_agent(**_fields(skills=[{"name": "help", "item": "helper"}])),
        ]
        for act in acts:
            with pytest.raises(BadRequestError) as refused:
                await _as("alice", act)
            assert str(refused.value) == "skill help: no stored file under .tai42-skills/helper/1.0.0"
            assert refused.value.extra == {"field": "skills"}
        mine = await _create("alice", "assistant", skills=[{"name": "guide", "source": "notes"}])
        assert mine["skills"] == [{"name": "guide", "source": "notes", "files": ["notes/n.md"]}]

    _in_app(body, _INSTALLED_SKILLS_MANIFEST)


@pytest.mark.usefixtures("installed_skill_files")
def test_an_installed_skill_whose_entry_names_no_folder_is_refused_naming_the_resolved_folder() -> None:
    async def body() -> None:
        with pytest.raises(BadRequestError) as refused:
            await _create("alice", "assistant", skills=[{"name": "b", "item": "bare"}])
        assert str(refused.value) == "skill b: no stored file under .tai42-skills/bare/2.0.0"
        assert refused.value.extra == {"field": "skills"}

    _in_app(body, _INSTALLED_SKILLS_MANIFEST)


@pytest.mark.usefixtures("installed_skill_files")
@pytest.mark.parametrize("door", list(_HTTP_SAVES))
def test_each_save_door_over_http_resolves_an_installed_skill_its_body_names_by_item(door: str) -> None:
    async def body() -> None:
        await _create("alice", "assistant")
        saved = await _http_save(door, {"skills": [{"name": "help", "item": "helper"}]})
        assert saved.status_code == 200, response_json(saved)
        if door != "validate":
            (entry,) = response_data(saved)["skills"]
            assert (entry["version"], entry["source"], entry["files"]) == (
                "1.0.0",
                ".tai42-skills/helper/1.0.0",
                _HELPER_FILES,
            )
        refused = await _http_save(door, {"skills": [{"name": "help", "item": "helper", "version": "1.0.0"}]})
        assert (refused.status_code, response_json(refused)) == (
            400,
            {"error": "skill help: version is the platform's; a save resolves it", "field": "skills"},
        )

    _in_app(body, _INSTALLED_SKILLS_MANIFEST)


@pytest.mark.usefixtures("installed_skill_files")
def test_the_body_the_get_version_command_prints_goes_back_through_the_save_version_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    routes = {
        ("GET", "/api/agents/assistant/versions/1"): (agents_router.get_agent_version, {"version": "1"}),
        ("POST", "/api/agents/assistant/versions"): (agents_router.save_agent_version, {}),
    }

    async def body() -> None:
        loop = asyncio.get_running_loop()

        def serve(request: httpx.Request) -> httpx.Response:
            handler, path_params = routes[request.method, request.url.path]
            sent = json.loads(request.content) if request.content else None
            served = json_request(request.method, request.url.path, body=sent, name="assistant", **path_params)
            answer = asyncio.run_coroutine_threadsafe(_as("alice", lambda: handler(served)), loop).result()
            return httpx.Response(answer.status_code, json=response_json(answer))

        def client(_: AppContext) -> ApiClient:
            return ApiClient("http://testserver", "test-key", transport=httpx.MockTransport(serve))

        monkeypatch.setattr(AppContext, "client", client)

        async def tai(*args: str) -> Result:
            # Off the loop: the command waits on answers the loop serves.
            return await asyncio.to_thread(CliRunner().invoke, cli_app.app, ["--json", "agents", *args])

        await _create(
            "alice",
            "assistant",
            skills=[{"name": "help", "item": "helper"}, {"name": "guide", "source": "guides"}],
            kind_folders=[{"name": "notes", "source": "notes"}],
        )
        printed = await tai("get-version", "assistant", "1")
        assert printed.exit_code == 0, printed.output
        first = json.loads(printed.output)["body"]
        file = tmp_path / "assistant.json"
        file.write_text(json.dumps(first))

        saved = await tai("save-version", "assistant", "--body-file", str(file))
        assert saved.exit_code == 0, saved.output
        assert json.loads(saved.output)["version"] == 2
        second = await _as("alice", lambda: template_reads.get_agent_version("assistant", "2"))
        assert second["body"].model_dump(mode="json") == first

    _in_app(body, _INSTALLED_SKILLS_MANIFEST)
