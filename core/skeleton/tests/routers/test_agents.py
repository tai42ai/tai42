"""Agents router tests — the ``/api/agents`` list door, the ``/api/agent-defaults`` and ``/api/skills`` reads, and
the conversion lines of a template on its saves, its reads and its rollback.

Handlers are driven directly (the router-test pattern).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import Response

from tai42_skeleton.app import instance
from tai42_skeleton.cli.openapi import build_openapi_spec
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.limits.defaults import PersonSettingsDefaults
from tai42_skeleton.operations.limits.effective import EffectiveLimits, values_in_effect
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.operations.sessions import template_reads, template_writes
from tai42_skeleton.routers import agents as router
from tai42_skeleton.sessions import kind_registry

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from .._http_requests import http_request, json_request
from .._http_responses import response_data, response_json
from ..operations.sessions._kinds import NeutralKind, kind_item
from ..versioning.conftest import FakeVersioningPg


def _make_get_request() -> Request:
    return http_request("GET", "/api/agents", client=("1.2.3.4", 1))


async def test_the_list_route_answers_the_one_list_in_the_data_envelope(monkeypatch):
    monkeypatch.setattr(template_reads, "component_store_configured", lambda _component: False)
    resp = await router.list_agents(_make_get_request())
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"items": [], "total": 0}}


async def test_the_defaults_read_answers_at_its_sibling_path_on_the_agents_door() -> None:
    get = build_openapi_spec()["paths"]["/api/agent-defaults"]["get"]
    assert get["operationId"] == "get_api_agent_defaults"
    resp = await router.get_agent_defaults(_make_get_request())
    assert resp.status_code == 200
    assert set(response_data(resp)) == {"tools", "instructions"}


def test_the_skills_read_answers_at_its_sibling_path_on_the_agents_door() -> None:
    get = build_openapi_spec()["paths"]["/api/skills"]["get"]
    assert get["operationId"] == "get_api_skills"
    skill = {"name": "writing-guide", "version": "1.2.0", "description": "House writing style."}

    async def read() -> Response:
        async with instance.app.app_context(Manifest.model_validate({"skills": [skill]})):
            return await router.list_skills(http_request("GET", "/api/skills", client=("1.2.3.4", 1)))

    resp = asyncio.run(read())
    assert resp.status_code == 200, response_json(resp)
    assert response_json(resp) == {"data": [skill]}


_PDF_TO_TEXT = {"from_format": "application/pdf", "to_format": "text/plain"}
#: A pair no conversion is declared for, of formats the platform does not offer.
_UNDECLARED = {"from_format": "application/x-acme", "to_format": "image/x-acme"}
_TWO_OF_ONE_FORMAT = [_PDF_TO_TEXT, {"from_format": "application/pdf", "to_format": "image/png"}]


@pytest.fixture
def alice_with_the_neutral_kind(versioning_pg: FakeVersioningPg, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """``alice`` acting with access control on, over an empty template store and the neutral kind installed."""

    async def limits(principal_id: str) -> EffectiveLimits:
        return EffectiveLimits(
            person=Person(key=principal_id, principal_ids=(principal_id,)),
            values=values_in_effect(PersonLimitsOverride(), PersonSettingsDefaults()),
        )

    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)
    monkeypatch.setattr(template_writes, "effective_limits", limits)
    kind_registry.reset_kind_registry()
    kind_registry.register_agent_kind(NeutralKind(), kind_item())
    with bound_caller_identity("alice"):
        yield
    kind_registry.reset_kind_registry()


#: Each save door: its handler, its path, its path params and the body members beside the template's.
_SAVES = {
    "create": (router.create_agent, "/api/agents", {}, {"name": "second"}),
    "new version": (router.save_agent_version, "/api/agents/assistant/versions", {"name": "assistant"}, {}),
    "validate": (router.validate_agent, "/api/agents/validate", {}, {}),
}


async def _save(door: str, **over: Any) -> Response:
    handler, path, path_params, beside = _SAVES[door]
    body = {"kind": "neutral", "instructions": "be brief", **beside, **over}
    return await handler(json_request("POST", path, body=body, **path_params))


async def _created(**over: Any) -> dict[str, Any]:
    resp = await _save("create", name="assistant", **over)
    assert resp.status_code == 200, response_json(resp)
    return response_data(resp)


async def _read() -> dict[str, Any]:
    return response_data(await router.get_agent(json_request("GET", "/api/agents/assistant", name="assistant")))


@pytest.mark.usefixtures("alice_with_the_neutral_kind")
async def test_a_create_and_a_new_version_take_the_lines_in_their_body() -> None:
    assert (await _created(conversions=[_PDF_TO_TEXT]))["conversions"] == [_PDF_TO_TEXT]
    saved = await _save("new version", conversions=[_UNDECLARED, _PDF_TO_TEXT])
    assert saved.status_code == 200, response_json(saved)
    assert (response_data(saved)["version"], response_data(saved)["conversions"]) == (2, [_UNDECLARED, _PDF_TO_TEXT])
    checked = await _save("validate", conversions=[_UNDECLARED])
    assert (checked.status_code, response_data(checked)) == (200, {"valid": True})


@pytest.mark.usefixtures("alice_with_the_neutral_kind")
@pytest.mark.parametrize("door", list(_SAVES))
async def test_each_save_door_refuses_two_lines_of_one_from_format(door: str) -> None:
    await _created()
    refused = await _save(door, conversions=_TWO_OF_ONE_FORMAT)
    assert (refused.status_code, response_json(refused)) == (
        400,
        {
            "error": "application/pdf is converted by two lines: a place has one line per from-format",
            "field": "conversions",
        },
    )
    assert (await _read())["version"] == 1
    listed = response_data(await router.list_agents(_make_get_request()))
    assert [row["name"] for row in listed["items"]] == ["assistant"]


@pytest.mark.usefixtures("alice_with_the_neutral_kind")
async def test_every_read_of_a_template_without_lines_gives_an_empty_list(versioning_pg: FakeVersioningPg) -> None:
    assert (await _created())["conversions"] == []
    # A version stored without the field reads as one with no line.
    del versioning_pg.versions[0]["body"]["conversions"]
    assert (await _read())["conversions"] == []
    path = "/api/agents/assistant/versions"
    versions = response_data(await router.list_agent_versions(json_request("GET", path, name="assistant")))
    assert [version["body"]["conversions"] for version in versions] == [[]]
    one = await router.get_agent_version(json_request("GET", f"{path}/1", name="assistant", version="1"))
    assert response_data(one)["body"]["conversions"] == []


@pytest.mark.usefixtures("alice_with_the_neutral_kind")
async def test_a_rollback_brings_that_version_s_lines_back() -> None:
    await _created(conversions=[_PDF_TO_TEXT])
    assert response_data(await _save("new version"))["conversions"] == []
    request = json_request("POST", "/api/agents/assistant/rollback", body={"version": 1}, name="assistant")
    rolled = await router.rollback_agent(request)
    assert rolled.status_code == 200, response_json(rolled)
    assert (await _read())["conversions"] == [_PDF_TO_TEXT]
