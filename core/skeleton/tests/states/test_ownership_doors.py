"""What the states' and the state templates' doors answer the owner, a sharee and a stranger, over the real service.

The store is in memory and access control is on: ``a`` owns the state ``alerts`` and the template ``t`` attached on it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.responses import Response
from tai42_contract.states.models import AttachBody
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.operations import state_shares, state_templates, states
from tai42_skeleton.routers import states as router
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states import views
from tai42_skeleton.states.service import StatesService

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from .._http_requests import json_request
from .._http_responses import response_data, response_error, response_json
from .fake_service_store import _STATE, FakeStatesStore, _template_doc

_TYPED = "def t_size: length;"
_COPY = "def t_size: length | .;"
_OF_A = {
    "owner": "a",
    "owner_display_name": "Alice",
    "enabled": True,
    "transferred_by": None,
    "transferred_at": None,
    "visibility": "private",
    "shared_with": None,
}


@pytest.fixture(autouse=True)
async def store(svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> FakeStatesStore:
    """``a``'s state with ``a``'s template attached and its jq file, every ownership write landing in the store."""
    held: FakeStatesStore = svc._store  # type: ignore[assignment]
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)
    facet = StatesFacet(SimpleNamespace(_states_service=svc))  # type: ignore[arg-type]
    for module in (states, state_templates, state_shares):
        monkeypatch.setattr(module, "states_facet", lambda: facet)

    async def names() -> dict[str, str]:
        return {"a": "Alice"}

    async def name(owner: str) -> str:
        return (await names()).get(owner, owner)

    async def copy(_name: str) -> str:
        return _COPY

    async def rewrite_state(name: str, ownership: StateOwnership) -> None:
        held.own_state(name, ownership)

    async def rewrite_template(name: str, ownership: StateTemplateOwnership) -> None:
        held.own_template(name, ownership)

    monkeypatch.setattr(views, "principal_display_names", names)
    monkeypatch.setattr(views, "shown_principal_name", name)
    monkeypatch.setattr(state_templates, "template_library_file", copy)
    monkeypatch.setattr(state_shares, "rewrite_state_ownership", rewrite_state)
    monkeypatch.setattr(state_shares, "rewrite_state_template_ownership", rewrite_template)
    with bound_caller_identity("a"):
        await svc.put_declaration(_STATE)
        await svc.put_template(_template_doc("t"), replace=False)
        await svc.attach("alerts", "t", AttachBody(path=["sub"]))
    held.declarations["alerts"]["updated_at"] = datetime(2030, 1, 1, tzinfo=UTC)
    held.templates["t"]["jq_source"] = _TYPED
    return held


async def _asked(handler: Any, caller: str, method: str = "GET", body: Any = None, **path_params: Any) -> Response:
    with bound_caller_identity(caller):
        return await handler(json_request(method, "/", body=body, **path_params))


async def _share(handler: Any, name: str, *people: str, caller: str = "a") -> Response:
    return await _asked(handler, caller, "POST", {"with": list(people)}, name=name)


def _ownership_of(row: dict[str, Any]) -> dict[str, Any]:
    return {field: row[field] for field in _OF_A}


# -- the ownership fields of the reads ------------------------------------------------------------


async def test_the_reads_of_a_state_answer_whose_it_is_and_its_last_write_as_an_iso_text() -> None:
    [listed] = response_data(await _asked(router.list_states, "a"))
    served = response_data(await _asked(router.get_state, "a", name="alerts"))
    assert _ownership_of(listed) == _ownership_of(served) == _OF_A
    assert listed["updated_at"] == served["updated_at"] == "2030-01-01T00:00:00Z"
    assert listed["schema"] == served["schema"] == _STATE.schema_


async def test_the_template_list_answers_whose_each_is_beside_the_catalog_columns() -> None:
    [listed] = response_data(await _asked(router.list_state_templates, "a"))
    assert _ownership_of(listed) == _OF_A
    assert (listed["name"], listed["attached_to_own"], listed["attached_to_others"]) == ("t", 1, 0)
    assert listed["delete_refusal"] == "state template t is attached on your state(s) alerts — detach yours"
    assert listed["shipped_default"] is False


async def test_a_sharee_reads_whom_a_state_and_a_template_are_shared_with() -> None:
    assert response_data(await _asked(router.list_states, "b")) == []
    assert response_data(await _asked(router.list_state_templates, "b")) == []
    await _share(router.share_state, "alerts", "b")
    await _share(router.share_state_template, "t", "b")
    shared = {**_OF_A, "visibility": "shared", "shared_with": ["b"]}
    [state] = response_data(await _asked(router.list_states, "b"))
    [template] = response_data(await _asked(router.list_state_templates, "b"))
    assert _ownership_of(state) == _ownership_of(template) == shared


async def test_an_owner_with_no_principal_row_goes_by_its_id(store: FakeStatesStore) -> None:
    store.own_state("alerts", StateOwnership(owner="gone", visibility="shared", shared_with=["a"]))
    [listed] = response_data(await _asked(router.list_states, "a"))
    assert listed["owner_display_name"] == "gone"


# -- a template's jq ------------------------------------------------------------------------------


async def test_a_template_s_jq_is_read_as_typed_by_its_owner_and_as_the_library_runs_it_by_a_sharee() -> None:
    owners = response_data(await _asked(router.get_state_template, "a", name="t"))
    assert (owners["document"]["name"], owners["jq"]) == ("t", _TYPED)
    private = await _asked(router.get_state_template, "b", name="t")
    assert (private.status_code, response_error(private)) == (404, "state template t is not yours or does not exist")
    await _share(router.share_state_template, "t", "b")
    assert response_data(await _asked(router.get_state_template, "b", name="t")) == {**owners, "jq": _COPY}


async def test_a_template_with_no_jq_file_answers_its_owner_null(store: FakeStatesStore) -> None:
    store.templates["t"]["jq_source"] = None
    assert response_data(await _asked(router.get_state_template, "a", name="t"))["jq"] is None


# -- the attachments ------------------------------------------------------------------------------

_ATTACHMENT_READS = {
    "list": (router.list_state_attachments, {"name": "alerts"}),
    "one": (router.get_state_attachment, {"name": "alerts", "template": "t"}),
    "referees": (router.state_template_referees, {"name": "alerts", "template": "t"}),
}


@pytest.mark.parametrize("read", _ATTACHMENT_READS.values(), ids=_ATTACHMENT_READS.keys())
async def test_the_attachments_of_a_state_are_read_by_who_reads_the_state(
    read, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none_held(_state: str, _template: str) -> list[Any]:
        return []

    monkeypatch.setattr(states, "detach_holders", none_held)
    handler, path_params = read
    refused = await _asked(handler, "b", **path_params)
    assert (refused.status_code, response_error(refused)) == (404, "state alerts is not yours or does not exist")
    await _share(router.share_state, "alerts", "b")
    assert (await _asked(handler, "b", **path_params)).status_code == 200


async def test_an_attachment_answers_what_binds_its_template_and_none_of_its_text() -> None:
    row = response_data(await _asked(router.get_state_attachment, "a", name="alerts", template="t"))
    assert (row["state"], row["template"], row["path"]) == ("alerts", "t", ["sub"])
    assert (row["attached"]["owner"], row["attached"]["enabled"]) == ("a", True)
    assert "schema" not in row["attached"]


# -- the attach's check ---------------------------------------------------------------------------


async def _check(caller: str, body: dict[str, Any], template: str = "u") -> Response:
    return await _asked(router.check_state_attach, caller, "POST", body, name="alerts", template=template)


async def test_the_check_answers_an_admitted_attach_and_writes_nothing(
    svc: StatesService, store: FakeStatesStore
) -> None:
    with bound_caller_identity("a"):
        await svc.put_template(_template_doc("u"), replace=False)
    before = (dict(store.attachments), store.declarations["alerts"]["version"])
    admitted = await _check("a", {"path": ["other"]})
    assert (admitted.status_code, response_data(admitted)) == (
        200,
        {"state": "alerts", "template": "u", "admitted": True},
    )
    assert (dict(store.attachments), store.declarations["alerts"]["version"]) == before


async def test_a_refused_check_answers_as_the_attach_does(svc: StatesService) -> None:
    with bound_caller_identity("a"):
        await svc.put_template(_template_doc("u"), replace=False)
    taken = {"path": ["sub"]}
    refused = await _check("a", taken)
    attach = await _asked(router.attach_state_template, "a", "PUT", taken, name="alerts", template="u")
    assert refused.status_code == attach.status_code == 409
    assert response_json(refused) == response_json(attach)
    malformed = await _check("a", {"path": 5})
    assert malformed.status_code == 422


async def test_the_check_asks_the_state_s_edit_and_the_template_s_use() -> None:
    await _share(router.share_state, "alerts", "b")
    sharee = await _check("b", {"path": ["other"]}, template="t")
    assert (sharee.status_code, response_error(sharee)) == (404, "state alerts is not yours or does not exist")
    absent = await _check("a", {"path": ["other"]}, template="none")
    assert absent.status_code == 404


# -- the shares -----------------------------------------------------------------------------------

_SHARES = {
    "state": (router.share_state, router.unshare_state, "alerts", "state"),
    "template": (router.share_state_template, router.unshare_state_template, "t", "state template"),
}
_EACH_KIND = pytest.mark.parametrize("kind", _SHARES.values(), ids=_SHARES.keys())


@_EACH_KIND
async def test_a_share_and_an_unshare_answer_the_sharing(kind) -> None:
    share, unshare, name, _noun = kind
    shared = await _share(share, name, "b")
    assert (shared.status_code, response_data(shared)) == (
        200,
        {"name": name, "visibility": "shared", "shared_with": ["b"]},
    )
    unshared = await _asked(unshare, "a", "POST", name=name)
    assert (unshared.status_code, response_data(unshared)) == (
        200,
        {"name": name, "visibility": "private", "shared_with": None},
    )


@_EACH_KIND
async def test_who_is_no_owner_shares_nothing_and_an_absent_name_answers_the_same(kind, store: FakeStatesStore) -> None:
    share, unshare, name, noun = kind
    await _share(share, name, "b")
    before = (dict(store.declarations), dict(store.templates))
    for refused in (await _share(share, name, "c", caller="b"), await _asked(unshare, "b", "POST", name=name)):
        assert (refused.status_code, response_error(refused)) == (404, f"{noun} {name} is not yours or does not exist")
    absent = await _share(share, "none", "b")
    assert (absent.status_code, response_error(absent)) == (404, f"{noun} none is not yours or does not exist")
    assert (dict(store.declarations), dict(store.templates)) == before


@_EACH_KIND
async def test_with_no_states_database_a_share_answers_501(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    share, _unshare, name, _noun = kind
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: False)
    refused = await _share(share, name, "b")
    assert (refused.status_code, response_json(refused)["code"]) == (501, "states-not-configured")
