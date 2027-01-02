"""Op-level characterization for the api-keys/scopes operations.

The route oracles (``tests/routers/test_api_keys*``) drive these ops end to end
through the adapter; this pins the operation-level edge branches directly — the
``_check_scope_subset`` branches, the ops' own ownership rejections, and the
``ValueError -> BadRequestError`` mappings — so each declared error class is
exercised at the operation itself, independent of the route surface. The acting-principal
resolution and the shared ownership predicate those ops call are pinned in
``test_authority``.
"""

from __future__ import annotations

import inspect

import pytest
from fastmcp.exceptions import ToolError, ValidationError
from fastmcp.tools import Tool
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control import api_key_lifecycle, management
from tai42_skeleton.access_control.policy_store import AcPolicyStore
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.operations.api_keys import capabilities, keys, ownership, policy_history, routes, scopes
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError, ForbiddenError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.projection import _make_tool

from .._fakes.access_control_gate import set_access_control
from .._fakes.memory_versioned_store import MemoryVersionedStore
from ..access_control.conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores


def _caller(*, caller_id="c", scopes=None, is_admin=False, owner_claim=None) -> authority.Caller:
    return authority.Caller(
        caller_id=caller_id,
        policy=AccessPolicy(scopes=scopes or []),
        is_admin=is_admin,
        owner_claim=owner_claim,
    )


def test_check_scope_subset_wildcard_caller_grants_anything():
    # A ``"*"`` caller may grant any scope — the early return, no excess computed.
    ownership._check_scope_subset(_caller(scopes=["*"]), ["anything", "at-all"])


# -- ownership rejections ----------------------------------------------------


async def test_edit_api_key_non_admin_unknown_key_is_not_found(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(caller_id="alice")))

    async def _no_body(_user_id):
        return None

    monkeypatch.setattr(management, "get_policy_body", _no_body)
    with pytest.raises(NotFoundError, match="user not found"):
        await keys.edit_api_key("ghost", {"description": "d"})


async def test_edit_api_key_non_admin_not_owned_is_forbidden(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(caller_id="alice")))

    async def _bob_body(_user_id):
        return {"policy_data": {OWNER_USER_ID_CLAIM: "bob"}}

    monkeypatch.setattr(management, "get_policy_body", _bob_body)
    with pytest.raises(ForbiddenError, match="only edit API keys you own"):
        await keys.edit_api_key("k1", {"description": "d"})


async def test_edit_api_key_non_admin_scope_superset_is_bad_request(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(caller_id="alice", scopes=["read"])))

    async def _own_body(_user_id):
        return {"policy_data": {OWNER_USER_ID_CLAIM: "alice"}}

    monkeypatch.setattr(management, "get_policy_body", _own_body)
    with pytest.raises(BadRequestError, match="exceed your own"):
        await keys.edit_api_key("k1", {"scopes": ["read", "write"]})


# -- the key tools read their input as the routes do -------------------------


def _key_tool(operation) -> Tool:
    return Tool.from_function(_make_tool(operation_metadata_of(operation)))


async def test_the_edit_tool_takes_a_condition_as_a_plain_object_and_only_the_fields_sent(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    edits: list[dict] = []

    async def _edit(**fields):
        edits.append(fields)
        return {"scopes": ["*"], "policy_data": {}, "condition": {"content": "true"}}

    async def _record(_user_id, _body):
        return None

    monkeypatch.setattr(api_key_lifecycle, "edit_user_payload", _edit)
    monkeypatch.setattr(keys, "_record_policy_version", _record)
    result = await _key_tool(keys.edit_api_key).run({"user_id": "k1", "updates": {"condition": {"content": "true"}}})
    assert result.structured_content == {"user_id": "k1", "updated": True}
    assert edits == [{"user_id": "k1", "condition": TemplatedText(content="true")}]


async def test_an_edit_naming_a_field_a_key_does_not_have_is_refused_by_its_name(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    with pytest.raises(ToolError, match=r"^invalid edit: unknown field scope$"):
        await _key_tool(keys.edit_api_key).run({"user_id": "k1", "updates": {"scope": ["read"]}})


@pytest.mark.parametrize("field", ["scopes", "description"])
async def test_an_edit_sending_null_for_a_field_that_cannot_be_cleared_is_bad_request(monkeypatch, field):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    with pytest.raises(BadRequestError, match=rf"^invalid edit: {field}: .*null"):
        await keys.edit_api_key("k1", {field: None})


@pytest.mark.parametrize("field", ["user_id", "description"])
async def test_the_create_tool_refuses_an_empty_user_id_and_an_empty_description(monkeypatch, field):
    async def _never(**_fields):
        raise AssertionError("a key was minted")

    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    monkeypatch.setattr(api_key_lifecycle, "add_user_api_key", _never)
    sent = {"user_id": "k1", "description": "d", "scopes": ["*"], "policy_data": None, "condition": None}
    with pytest.raises(ValidationError, match=rf"(?s){field}.*at least 1 character"):
        await _key_tool(keys.create_api_key).run({**sent, "owner_user_id": "alice", field: ""})


# -- ValueError -> BadRequestError mappings ----------------------------------


async def test_add_scope_url_value_error_maps_to_bad_request(monkeypatch):

    async def _boom(_scope_id, _url, _pattern):
        raise ValueError("bad scope mapping")

    monkeypatch.setattr(management, "add_url_to_scope", _boom)
    with pytest.raises(BadRequestError, match="bad scope mapping"):
        await scopes.add_scope_url("s", "/u", None)


async def test_delete_scope_value_error_maps_to_bad_request(monkeypatch):
    async def _boom(_scope_id):
        raise ValueError("cannot delete")

    monkeypatch.setattr(management, "remove_scope", _boom)
    with pytest.raises(BadRequestError, match="cannot delete"):
        await scopes.delete_scope("s")


async def test_revoke_api_key_value_error_maps_to_bad_request(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))

    async def _boom(_user_id):
        raise ValueError("revoke failed")

    monkeypatch.setattr(api_key_lifecycle, "revoke_api_key", _boom)
    with pytest.raises(BadRequestError, match="revoke failed"):
        await keys.revoke_api_key("k1")


async def test_rollback_policy_restore_value_error_maps_to_bad_request(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(policy_history, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")

    class _Store:
        async def get_version(self, _user_id, _version):
            return SimpleNamespace(body={"scopes": []})

    monkeypatch.setattr(policy_history, "ac_policy_store", lambda: _Store())

    async def _boom(_user_id, _body):
        raise ValueError("restore rejected")

    monkeypatch.setattr(management, "restore_policy_body", _boom)
    with pytest.raises(BadRequestError, match="restore rejected"):
        await policy_history.rollback_policy("k1", 1)


# -- what a write of the route table answers ---------------------------------


@pytest.fixture
def routed(monkeypatch) -> tuple[FakeAccessControlPg, MemoryVersionedStore]:
    """The policy store over a fake Postgres, and the policies' version history."""
    pg, history = FakeAccessControlPg(), MemoryVersionedStore()
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    monkeypatch.setattr(ownership, "ac_policy_store", lambda: AcPolicyStore(history))
    return pg, history


def _recorded_scopes(history: MemoryVersionedStore) -> dict[str, list[list[str]]]:
    """The scopes of every recorded version, by the principal it is of."""
    return {
        name: [body["scopes"] for body, _tags in document["versions"].values()]
        for (_kind, name), document in history.docs.items()
    }


async def test_a_scope_s_delete_answers_the_count_of_the_keys_rewritten(routed):
    pg, history = routed
    pg.add_route("/a", "scope-a")
    pg.add_route("/b", "scope-a")
    pg.add_policy("k1", scopes=["scope-a", "keep"])
    assert await scopes.delete_scope("scope-a") == {"scope_id": "scope-a", "rewritten_keys": 1}
    assert _recorded_scopes(history) == {"k1": [["keep"]]}


@pytest.mark.parametrize(
    ("write", "answered"),
    [
        (lambda: scopes.add_scope_url("scope-b", "/a", None), {"scope_id": "scope-b", "url": "/a"}),
        (lambda: scopes.remove_scope_url("/a"), {"url": "/a"}),
        (lambda: routes.pin_public_route("/a", None), {"url": "/a"}),
    ],
    ids=["map", "remove", "pin"],
)
async def test_a_route_write_answers_the_scope_it_emptied_and_records_each_policy_it_rewrote(routed, write, answered):
    pg, history = routed
    pg.add_route("/a", "scope-a")
    pg.add_policy("k1", scopes=["scope-a", "keep"])
    pg.add_policy("k2", scopes=["scope-a"])
    pg.add_policy("k3", scopes=["keep"])
    assert await write() == {**answered, "emptied_scope": "scope-a", "rewritten_keys": 2}
    assert _recorded_scopes(history) == {"k1": [["keep"]], "k2": [[]]}


@pytest.mark.parametrize(
    "write",
    [
        lambda: scopes.add_scope_url("scope-b", "/a", None),
        lambda: scopes.remove_scope_url("/a"),
        lambda: routes.pin_public_route("/a", None),
    ],
    ids=["map", "remove", "pin"],
)
async def test_a_route_write_that_leaves_the_scope_an_address_answers_none_emptied(routed, write):
    pg, history = routed
    pg.add_route("/a", "scope-a")
    pg.add_route("/b", "scope-a")
    pg.add_policy("k1", scopes=["scope-a"])
    answer = await write()
    assert (answer["emptied_scope"], answer["rewritten_keys"]) == (None, 0)
    assert history.docs == {}


# -- modify_api_key_scopes ---------------------------------------------------


def _install_scope_store(monkeypatch, stored_body):
    """Stub the read-merge-write store tail so the op runs without a live backend.
    Returns a dict capturing the scopes ``edit_user_payload`` was asked to persist."""
    captured: dict = {}

    async def _body(_user_id):
        return stored_body

    async def _edit(*, user_id, scopes):
        # The management writer invalidates the policy cache itself; the door never bumps.
        captured["scopes"] = scopes
        return {**stored_body, "scopes": scopes}

    async def _record(_user_id, _body):
        captured["recorded"] = _body

    monkeypatch.setattr(management, "get_policy_body", _body)
    monkeypatch.setattr(api_key_lifecycle, "edit_user_payload", _edit)
    monkeypatch.setattr(keys, "_record_policy_version", _record)
    return captured


async def test_modify_scopes_add_appends_in_order(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    captured = _install_scope_store(monkeypatch, {"scopes": ["read"], "policy_data": {}})
    result = await keys.modify_api_key_scopes("k1", add=["write", "admin"])
    assert result == {"user_id": "k1", "updated": True, "scopes": ["read", "write", "admin"]}
    assert captured["scopes"] == ["read", "write", "admin"]


async def test_modify_scopes_remove_keeps_stored_order(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    captured = _install_scope_store(monkeypatch, {"scopes": ["read", "write"], "policy_data": {}})
    result = await keys.modify_api_key_scopes("k1", remove=["read"])
    assert result["scopes"] == ["write"]
    assert captured["scopes"] == ["write"]


async def test_modify_scopes_add_and_remove_in_one_call(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    _install_scope_store(monkeypatch, {"scopes": ["read"], "policy_data": {}})
    result = await keys.modify_api_key_scopes("k1", add=["write"], remove=["read"])
    assert result["scopes"] == ["write"]


async def test_modify_scopes_both_empty_is_bad_request(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    with pytest.raises(BadRequestError, match="nothing to change"):
        await keys.modify_api_key_scopes("k1")


async def test_modify_scopes_duplicate_add_is_bad_request(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    _install_scope_store(monkeypatch, {"scopes": ["read"], "policy_data": {}})
    with pytest.raises(BadRequestError, match="read"):
        await keys.modify_api_key_scopes("k1", add=["read"])


async def test_modify_scopes_absent_remove_is_not_found(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))
    _install_scope_store(monkeypatch, {"scopes": ["read"], "policy_data": {}})
    with pytest.raises(NotFoundError, match="write"):
        await keys.modify_api_key_scopes("k1", remove=["write"])


async def test_modify_scopes_unknown_user_is_not_found(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(is_admin=True)))

    async def _no_body(_user_id):
        return None

    monkeypatch.setattr(management, "get_policy_body", _no_body)
    with pytest.raises(NotFoundError, match="user not found"):
        await keys.modify_api_key_scopes("ghost", add=["read"])


async def test_modify_scopes_non_admin_other_owner_is_forbidden(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(caller_id="alice", scopes=["read"])))
    _install_scope_store(monkeypatch, {"scopes": ["read"], "policy_data": {OWNER_USER_ID_CLAIM: "bob"}})
    with pytest.raises(ForbiddenError, match="only edit API keys you own"):
        await keys.modify_api_key_scopes("k1", add=["read"])


async def test_modify_scopes_non_admin_add_exceeding_subset_is_bad_request(monkeypatch):
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(caller_id="alice", scopes=["read"])))
    _install_scope_store(monkeypatch, {"scopes": ["read"], "policy_data": {OWNER_USER_ID_CLAIM: "alice"}})
    with pytest.raises(BadRequestError, match="exceed your own"):
        await keys.modify_api_key_scopes("k1", add=["write"])


async def test_modify_scopes_non_admin_removes_own_scope(monkeypatch):
    # Removing a scope never widens authority, so a non-admin owner may remove even a
    # scope not in its own set — the subset gate applies only to additions.
    monkeypatch.setattr(keys, "resolve_caller", lambda: _make(_caller(caller_id="alice", scopes=["read"])))
    captured = _install_scope_store(
        monkeypatch, {"scopes": ["read", "write"], "policy_data": {OWNER_USER_ID_CLAIM: "alice"}}
    )
    result = await keys.modify_api_key_scopes("k1", remove=["write"])
    assert result["scopes"] == ["read"]
    assert captured["scopes"] == ["read"]


async def test_modify_scopes_disabled_refuses(monkeypatch):
    monkeypatch.setattr(keys, "access_control_settings", lambda: AccessControlSettings(enable=False))
    with pytest.raises(NotSupportedError) as exc_info:
        await keys.modify_api_key_scopes("k1", add=["read"])
    assert exc_info.value.extra["code"] == "access-control-disabled"


# -- OFF state: access control disabled --------------------------------


async def test_list_scopes_disabled_answers_empty(monkeypatch):
    # Gate disabled → the honest empty mapping, no store touched.
    monkeypatch.setattr(scopes, "access_control_settings", lambda: AccessControlSettings(enable=False))
    assert await scopes.list_scopes() == {}


async def test_create_api_key_disabled_refuses(monkeypatch):
    # Gate disabled → refuse the mint with a named, machine-readable reason. The OFF
    # gate fires before resolve_caller, so no acting principal is needed.
    monkeypatch.setattr(keys, "access_control_settings", lambda: AccessControlSettings(enable=False))
    with pytest.raises(NotSupportedError) as exc_info:
        await keys.create_api_key("u", "d", [], None, None, None)
    assert exc_info.value.extra["code"] == "access-control-disabled"


async def test_list_reads_disabled_answer_empty(monkeypatch):
    # Every disabled READ door answers its honest empty shape, never a store read
    # under the synthetic admin.
    for doors in (keys, routes):
        monkeypatch.setattr(doors, "access_control_settings", lambda: AccessControlSettings(enable=False))
    assert await routes.list_routes() == []
    assert await routes.list_public_routes() == []
    assert await keys.list_tokens_payload() == []


async def test_edit_and_revoke_disabled_refuse(monkeypatch):
    # Both key mutations refuse with the -disabled code when access control is off.
    monkeypatch.setattr(keys, "access_control_settings", lambda: AccessControlSettings(enable=False))
    with pytest.raises(NotSupportedError) as edit_exc:
        await keys.edit_api_key("u", {"description": "x"})
    assert edit_exc.value.extra["code"] == "access-control-disabled"
    with pytest.raises(NotSupportedError) as revoke_exc:
        await keys.revoke_api_key("u")
    assert revoke_exc.value.extra["code"] == "access-control-disabled"


@pytest.mark.parametrize("write", [scopes.add_scope_url, routes.pin_public_route])
def test_a_route_write_offers_keep_pattern_as_optional(write):
    assert inspect.signature(write).parameters["keep_pattern"].default is False


@pytest.mark.parametrize("url", ["/a\\b", "/a%00b", "/a%01b"])
async def test_route_writers_refuse_a_malformed_url_with_bad_request(url):
    # The route-table writers store the canonical url; a url with no canonical form names
    # no row, so every route door answers 400 before the store is touched.
    with pytest.raises(BadRequestError, match="path"):
        await scopes.add_scope_url("s", url, None)
    with pytest.raises(BadRequestError, match="path"):
        await scopes.remove_scope_url(url)
    with pytest.raises(BadRequestError, match="path"):
        await routes.pin_public_route(url, None)
    with pytest.raises(BadRequestError, match="path"):
        await routes.unpin_public_route(url)


async def test_residual_mutations_disabled_refuse(monkeypatch):
    # Every remaining scope/public-route/claim/policy mutation refuses with the
    # -disabled code, gated BEFORE any store access — an anonymous caller (synthetic
    # admin with the gate off) can never write into the disabled feature's store.
    for doors in (keys, policy_history, routes, scopes):
        monkeypatch.setattr(doors, "access_control_settings", lambda: AccessControlSettings(enable=False))

    # Any store touch would be a bug: fail loudly if the gate lets execution fall through.
    def _boom(*_a, **_k):
        raise AssertionError("store touched with access control disabled")

    for attr in (
        "add_url_to_scope",
        "remove_url_from_scope",
        "remove_scope",
        "pin_route_public",
        "unpin_public_route",
        "restore_policy_body",
    ):
        monkeypatch.setattr(management, attr, _boom)
    for doors in (keys, policy_history):
        monkeypatch.setattr(doors, "resolve_caller", lambda: _make(_caller(is_admin=True)))

    async def _call(coro):
        with pytest.raises(NotSupportedError) as exc:
            await coro
        assert exc.value.extra["code"] == "access-control-disabled"

    await _call(scopes.add_scope_url("s", "/u", None))
    await _call(scopes.remove_scope_url("/u"))
    await _call(scopes.delete_scope("s"))
    await _call(routes.pin_public_route("/u", None))
    await _call(routes.unpin_public_route("/u"))
    await _call(keys.create_claim_link("sk-x", None))
    await _call(policy_history.rollback_policy("u", 1))


async def test_role_and_version_reads_disabled_answer_empty(monkeypatch):
    # The two admin-only reads answer the honest empty list when access control is off,
    # never a store read under the synthetic admin.
    for doors in (capabilities, policy_history):
        monkeypatch.setattr(doors, "access_control_settings", lambda: AccessControlSettings(enable=False))
    assert await capabilities.list_roles() == []
    assert await policy_history.list_policy_versions("u") == []


# -- helper ------------------------------------------------------------------


async def _make(caller: authority.Caller) -> authority.Caller:
    return caller


@pytest.fixture(autouse=True)
def _access_control_on(monkeypatch):
    """Access control on: key management refuses with it off, which a test asserts by turning it off itself."""
    set_access_control(monkeypatch, enable=True)


@pytest.fixture(autouse=True)
def _no_bound_caller():
    # Ensure the request-user contextvar is clean around each op-level test.
    token = set_request_user_id(None)
    try:
        yield
    finally:
        reset_request_user_id(token)
