"""The variables' doors: the read of those in reach, the create, and the owner's replace, share, unshare and delete."""

from __future__ import annotations

import base64
from collections.abc import Collection
from typing import Any

import pytest
from starlette.responses import Response
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.oauth.crypto import decrypt
from tai42_skeleton.operations import variables as operations
from tai42_skeleton.ownership import check
from tai42_skeleton.routers import variables as router
from tai42_skeleton.variables import ownership, store
from tai42_skeleton.variables.store import StoredVariable

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import set_ownership_gate
from .._http_requests import http_request, json_request, path_params_request
from .._http_responses import response_data, response_error
from ._memory_store import NOW, MemoryVariables, install_memory_variables, stored_variable

_READ_VARIABLES = store.read_variables
_NOT_REACHED = "variable REGION is not yours or does not exist"
_TIMES = ("created_at", "updated_at")


@pytest.fixture(autouse=True)
def stored(monkeypatch: pytest.MonkeyPatch) -> MemoryVariables:
    """Alice's plain ``REGION`` and secret ``TOKEN``, the ownership rule on, every owner live and named."""
    monkeypatch.setenv("CONNECTORS_KEK", base64.b64encode(bytes(range(32))).decode("ascii"))
    reset_all_settings()

    async def readable(tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags) & {"variables"}

    async def one_name(principal: str) -> str:
        return principal.capitalize()

    async def every_name() -> dict[str, str]:
        return {"alice": "Alice", "bob": "Bob"}

    set_ownership_gate(monkeypatch, enable=True)
    every_owner_live(monkeypatch)
    monkeypatch.setattr(check, "readable_feature_tags", readable)
    monkeypatch.setattr(operations, "shown_principal_name", one_name)
    monkeypatch.setattr(operations, "principal_display_names", every_name)
    return install_memory_variables(
        monkeypatch, stored_variable("REGION", "north"), stored_variable("TOKEN", sealed=b"sealed")
    )


async def _list() -> Response:
    return await router.list_variables(http_request(path="/api/variables"))


async def _get(name: str) -> Response:
    return await router.get_variable(path_params_request(name=name))


async def _create(**body: Any) -> Response:
    return await router.create_variable(json_request("POST", "/api/variables", body=body))


async def _replace(name: str, **body: Any) -> Response:
    return await router.replace_variable(json_request("PUT", f"/api/variables/{name}", body=body, name=name))


async def _delete(name: str) -> Response:
    return await router.delete_variable(json_request("DELETE", f"/api/variables/{name}", name=name))


async def _share(name: str, share_with: list[str] | str) -> Response:
    path = f"/api/variables/{name}/share"
    return await router.share_variable(json_request("POST", path, body={"with": share_with}, name=name))


async def _unshare(name: str) -> Response:
    return await router.unshare_variable(json_request("POST", f"/api/variables/{name}/unshare", name=name))


def _view(name: str, value: str | None, **told: Any) -> dict[str, Any]:
    """The view of alice's variable ``name``, undated: private and holding a value unless ``told`` otherwise."""
    return {
        "name": name,
        "value": value,
        "secret": value is None,
        "has_value": True,
        "owner": "alice",
        "owner_display_name": "Alice",
        "visibility": "private",
        "shared_with": None,
        "enabled": True,
        "transferred_by": None,
        "transferred_at": None,
        **told,
    }


def _undated(view: dict[str, Any]) -> dict[str, Any]:
    return {field: told for field, told in view.items() if field not in _TIMES}


def _refusal(response: Response) -> tuple[int, str]:
    return response.status_code, response_error(response)


# -- the reads ---------------------------------------------------------------


async def test_the_owner_reads_a_plain_value_and_a_secret_s_name(stored: MemoryVariables) -> None:
    views = [_view("REGION", "north"), _view("TOKEN", None)]
    with bound_caller_identity("alice"):
        listed = response_data(await _list())["items"]
        read = [response_data(await _get(name)) for name in ("REGION", "TOKEN")]

    assert listed == read
    assert [_undated(view) for view in listed] == views


async def test_a_secret_emptied_at_a_move_is_said_to_hold_no_value(stored: MemoryVariables) -> None:
    stored["TOKEN"] = stored_variable("TOKEN", transferred_by="root", transferred_at=NOW)
    with bound_caller_identity("alice"):
        listed = {view["name"]: view["has_value"] for view in response_data(await _list())["items"]}
        read = response_data(await _get("TOKEN"))

    assert listed == {"REGION": True, "TOKEN": False}
    assert (read["value"], read["secret"], read["has_value"], read["transferred_by"]) == (None, True, False, "root")


async def test_a_secret_deleted_while_the_list_is_read_is_never_said_to_hold_no_value(
    monkeypatch: pytest.MonkeyPatch, stored: MemoryVariables
) -> None:
    async def read_then_deleted() -> list[StoredVariable]:
        listed = await stored.read_every_variable()
        del stored["TOKEN"]
        return listed

    monkeypatch.setattr(store, "read_every_variable", read_then_deleted)
    with bound_caller_identity("alice"):
        listed = {view["name"]: view["has_value"] for view in response_data(await _list())["items"]}

    assert listed == {"REGION": True, "TOKEN": True}


async def test_a_deployment_with_no_database_lists_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "variable_store_configured", lambda: False)
    with bound_caller_identity("alice"):
        assert response_data(await _list()) == {"items": []}


async def test_an_empty_plain_value_is_a_value(stored: MemoryVariables) -> None:
    stored["REGION"] = stored_variable("REGION", "")
    with bound_caller_identity("alice"):
        read = response_data(await _get("REGION"))
    assert (read["value"], read["has_value"]) == ("", True)


async def test_a_sharee_reads_what_is_shared_and_nothing_else(stored: MemoryVariables) -> None:
    with bound_caller_identity("bob"):
        assert response_data(await _list()) == {"items": []}
        assert _refusal(await _get("REGION")) == (404, _NOT_REACHED)

    stored["REGION"] = stored_variable("REGION", "north", visibility="shared", shared_with=["bob"])
    with bound_caller_identity("bob"):
        [view] = response_data(await _list())["items"]
    assert (view["name"], view["value"], view["owner_display_name"]) == ("REGION", "north", "Alice")


async def test_a_name_nothing_stands_under_is_out_of_reach() -> None:
    with bound_caller_identity("alice"):
        assert _refusal(await _get("ABSENT")) == (404, "variable ABSENT is not yours or does not exist")


# -- the create --------------------------------------------------------------


async def test_a_create_keeps_the_text_as_given_and_is_its_maker_s_alone(stored: MemoryVariables) -> None:
    with bound_caller_identity("alice"):
        created = await _create(name="API_KEY", value=" two\nlines ")

    assert created.status_code == 200
    assert _undated(response_data(created)) == _view("API_KEY", " two\nlines ")
    assert (stored["API_KEY"].record.value, stored["API_KEY"].sealed_value) == (" two\nlines ", None)


async def test_a_secret_is_sealed_under_its_name_and_answered_by_no_door(stored: MemoryVariables) -> None:
    with bound_caller_identity("alice"):
        answers = [
            await _create(name="API_KEY", value="s\u00e9cret", secret=True),
            await _get("API_KEY"),
            await _list(),
            await _replace("API_KEY", value="s\u00e9cret again"),
        ]

    assert _undated(response_data(answers[0])) == _view("API_KEY", None)
    assert all(b"cret" not in bytes(answer.body).replace(b'"secret"', b"") for answer in answers)
    kept = stored["API_KEY"]
    assert kept.record.value is None
    assert kept.sealed_value is not None
    assert decrypt(kept.sealed_value, aad="API_KEY").decode() == "s\u00e9cret again"


@pytest.mark.parametrize("name", ["", "region", "2A", "A-B", "X" * 65])
async def test_an_unlawful_name_is_refused_with_the_law(stored: MemoryVariables, name: str) -> None:
    before = dict(stored)
    with bound_caller_identity("alice"):
        refused = await _create(name=name, value="x")
    assert _refusal(refused) == (400, f"variable name {name} must match ^[A-Z][A-Z0-9_]{{0,63}}$")
    assert stored == before


@pytest.mark.parametrize("caller", ["alice", "bob"])
async def test_a_taken_name_is_refused_in_and_out_of_reach(stored: MemoryVariables, caller: str) -> None:
    before = dict(stored)
    with bound_caller_identity(caller):
        refused = await _create(name="REGION", value="x")
    assert _refusal(refused) == (409, "variable REGION already exists")
    assert stored == before


async def test_a_create_naming_an_owner_is_refused(stored: MemoryVariables) -> None:
    with bound_caller_identity("alice"):
        assert (await _create(name="API_KEY", value="x", owner="bob")).status_code == 400
    assert "API_KEY" not in stored


async def test_a_secret_with_no_sealing_key_is_refused(
    monkeypatch: pytest.MonkeyPatch, stored: MemoryVariables
) -> None:
    monkeypatch.delenv("CONNECTORS_KEK")
    reset_all_settings()
    with bound_caller_identity("alice"):
        refused = await _create(name="API_KEY", value="x", secret=True)
        plain = await _create(name="PLAIN", value="x")
    assert (refused.status_code, plain.status_code) == (501, 200)
    assert "API_KEY" not in stored


# -- the owner's acts --------------------------------------------------------


async def test_a_replace_changes_the_value_and_its_date_alone(stored: MemoryVariables) -> None:
    before = stored["REGION"].record
    with bound_caller_identity("alice"):
        replaced = response_data(await _replace("REGION", value="south"))

    after = stored["REGION"].record
    assert _undated(replaced) == _view("REGION", "south")
    assert after == before.model_copy(update={"value": "south", "updated_at": after.updated_at})
    assert after.updated_at != before.updated_at


async def test_a_replace_refills_an_emptied_secret(stored: MemoryVariables) -> None:
    stored["TOKEN"] = stored_variable("TOKEN")
    with bound_caller_identity("alice"):
        replaced = response_data(await _replace("TOKEN", value="again"))
    sealed = stored["TOKEN"].sealed_value
    assert (replaced["value"], replaced["has_value"]) == (None, True)
    assert sealed is not None
    assert decrypt(sealed, aad="TOKEN") == b"again"


async def test_a_replace_takes_the_value_alone(stored: MemoryVariables) -> None:
    before = dict(stored)
    with bound_caller_identity("alice"):
        assert (await _replace("REGION", value="x", secret=True)).status_code == 400
    assert stored == before


async def test_a_delete_removes_the_variable(stored: MemoryVariables) -> None:
    with bound_caller_identity("alice"):
        deleted = await _delete("REGION")
        assert (deleted.status_code, response_data(deleted)) == (200, {"name": "REGION"})
        assert _refusal(await _delete("REGION")) == (404, _NOT_REACHED)
    assert list(stored) == ["TOKEN"]


async def test_a_sharee_does_none_of_the_owner_s_acts(stored: MemoryVariables) -> None:
    stored["REGION"] = stored_variable("REGION", "north", visibility="shared", shared_with=["bob"])
    before = dict(stored)
    with bound_caller_identity("bob"):
        for refused in (
            await _replace("REGION", value="x"),
            await _delete("REGION"),
            await _share("REGION", ["carol"]),
            await _unshare("REGION"),
        ):
            assert _refusal(refused) == (404, _NOT_REACHED)
    assert stored == before


@pytest.mark.parametrize("name", ["REGION", "TOKEN"])
async def test_a_share_and_an_unshare_answer_the_sharing_and_never_the_value(
    stored: MemoryVariables, name: str
) -> None:
    private = stored[name]
    with bound_caller_identity("alice"):
        shared = await _share(name, ["bob"])
        assert stored[name].record == private.record.reshared(["bob"])
        unshared = await _unshare(name)

    assert (shared.status_code, response_data(shared)) == (
        200,
        {"name": name, "visibility": "shared", "shared_with": ["bob"]},
    )
    assert (unshared.status_code, response_data(unshared)) == (
        200,
        {"name": name, "visibility": "private", "shared_with": None},
    )
    assert stored[name] == private


async def test_a_key_does_not_share_with_everyone(stored: MemoryVariables) -> None:
    with bound_caller_identity("k-alice", owner="alice"):
        refused = await _share("REGION", "*")
    assert (refused.status_code, stored["REGION"].record.visibility) == (403, "private")


async def test_with_no_database_a_named_variable_s_doors_answer_501(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "component_store_configured", lambda _component: False)
    monkeypatch.setattr(store, "read_variables", _READ_VARIABLES)
    monkeypatch.setattr(ownership, "read_variables", _READ_VARIABLES)
    with bound_caller_identity("alice"):
        for refused in (await _get("REGION"), await _replace("REGION", value="x"), await _share("REGION", ["bob"])):
            assert refused.status_code == 501
