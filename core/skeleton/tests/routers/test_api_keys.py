"""The API-keys/scopes router driven against the Postgres policy store.

Covers the full scope + key CRUD round-trip, malformed-body and not-found
handling, the route-order pin (``/scopes/urls`` must not hit the ``{scope_id}``
capture), and the port's definition of done: a key minted through the create
route authenticates against the live ``RedisApiKeyProvider`` (its identity record
lives on Redis) and carries its scopes through the live ``PolicyEnforcer`` (which
reads the policy from the PG store); a revoked key stops authenticating within one
request; and a scope edit is visible to a warm policy cache the instant the version
is bumped, without waiting out the ttl.

Backends: the POLICY store is Postgres (the ``FakeAccessControlPg``); the identity
record, live context, and version counter are on Redis (the ``FakeRedis``); the
``ac_policy`` version HISTORY is the in-memory ``MemoryVersionedStore``.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, ClassVar, cast

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.template import TemplateBodyError, TemplatedText
from tai42_identity_redis.redis_api_key_provider import RedisApiKeyProvider
from tai42_kit.access_control import registry
from tai42_kit.clients.testing import client_ctx_yielding
from tests._route_generations import ProbeRoute, commit_generation, stage_generation

from tai42_skeleton.access_control import api_key_lifecycle, management
from tai42_skeleton.access_control import claim_links as claim_links_module
from tai42_skeleton.access_control import store as store_module
from tai42_skeleton.access_control.policy import PolicyEnforcer
from tai42_skeleton.access_control.policy_store import AcPolicyStore
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.app import epoch as epoch_module
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.operations.api_keys import capabilities, keys, me, ownership, policy_history
from tai42_skeleton.routers import api_keys

from .._fakes.access_control_gate import set_access_control
from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.stored_file_ownership import install_held_stored_files
from .._http_responses import response_data, response_error
from .._identity_provider import install_sole_identity_provider
from ..access_control.conftest import (
    GUARD_LOCK_SQL,
    FakeAccessControlPg,
    FakeRedis,
    SpyApiKeyProvider,
    install_access_control_stores,
)

S = access_control_settings()


@dataclass
class _Fakes:
    """The two backends the router drives: the Postgres policy store and the Redis
    that holds the identity record + live context + version counter."""

    pg: FakeAccessControlPg
    redis: FakeRedis


class _Req:
    """A structural stand-in for Starlette's ``Request`` the handlers read
    ``json()`` / ``path_params`` / ``query_params`` off of."""

    def __init__(
        self,
        *,
        body: object = None,
        path_params: dict[str, str] | None = None,
        query: dict[str, str] | None = None,
    ) -> None:
        self._body = body
        self.path_params = path_params or {}
        self.query_params = query or {}

    async def json(self) -> object:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _req(**kwargs: Any) -> Request:
    return cast(Request, _Req(**kwargs))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, process_app_bound: TaiMCP) -> _Fakes:
    """Wire the two fakes behind the management module (which the router drives) AND
    the live provider/policy readers, so a key written by a route resolves back
    through the real enforcement code."""
    pg = FakeAccessControlPg()
    # The admin caller every mint defaults its owner to (see ``_admin_caller``) is a
    # principal holding its admin policy — every api key belongs to one, and a key whose
    # owner has no policy carries no authority.
    pg.add_principal("test-admin", kind="human", display_name="Test Admin")
    pg.add_policy("test-admin", scopes=["*"])
    redis = FakeRedis(strings={}, hashes={})
    install_access_control_stores(monkeypatch, pg, redis)
    monkeypatch.setattr(claim_links_module, "client_ctx", client_ctx_yielding(redis))
    # A condition renders through a manager of this test's own, over the storage the test installs.
    monkeypatch.setattr(process_app_bound, "_resource_manager_cache", None)
    return _Fakes(pg, redis)


# -- scope CRUD round-trip (all four scope routes) ---------------------------


async def test_scope_crud_round_trip(store: _Fakes) -> None:
    # add scope url
    resp = await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    assert resp.status_code == 200
    assert response_data(resp) == {"scope_id": "scope-a", "url": "/a", "emptied_scope": None, "rewritten_keys": 0}

    # a second url on the same scope
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/b"}))

    # list scopes
    resp = await api_keys.list_scopes(_req())
    assert response_data(resp) == {"/a": "scope-a", "/b": "scope-a"}

    # remove one url (route-order pin exercised in its own test)
    resp = await api_keys.remove_scope_url(_req(body={"url": "/a"}))
    assert response_data(resp) == {"url": "/a", "emptied_scope": None, "rewritten_keys": 0}
    assert (await management.get_all_existing_scopes()) == {"/b": "scope-a"}

    # delete the scope
    resp = await api_keys.delete_scope(_req(path_params={"scope_id": "scope-a"}))
    assert resp.status_code == 200
    assert response_data(resp) == {"scope_id": "scope-a", "rewritten_keys": 0}
    assert (await management.get_all_existing_scopes()) == {}


async def test_delete_scope_counts_the_keys_rewritten_and_not_its_routes(store: _Fakes) -> None:
    store.pg.add_route("/a", "scope-a")
    store.pg.add_route("/b", "scope-a")
    store.pg.add_policy("k1", scopes=["scope-a", "keep"])
    resp = await api_keys.delete_scope(_req(path_params={"scope_id": "scope-a"}))
    assert response_data(resp) == {"scope_id": "scope-a", "rewritten_keys": 1}
    assert store.pg.policy("k1")["scopes"] == ["keep"]


@pytest.mark.parametrize("door", ["scopes", "public-routes"])
async def test_a_pattern_that_does_not_compile_is_a_400_naming_its_field(store: _Fakes, door: str) -> None:
    if door == "scopes":
        resp = await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a", "pattern": "("}))
    else:
        resp = await api_keys.pin_public_route(_req(body={"url": "/a", "pattern": "("}))
    assert resp.status_code == 400
    assert json.loads(bytes(resp.body)) == {
        "error": "pattern '(' does not compile: missing ), unterminated subpattern at position 0",
        "field": "pattern",
    }
    assert store.pg.routes == []


async def test_delete_unknown_scope_is_404(store: _Fakes) -> None:
    resp = await api_keys.delete_scope(_req(path_params={"scope_id": "ghost"}))
    assert resp.status_code == 404
    assert "not found" in response_error(resp)


async def test_remove_scope_url_does_not_delete_scope(store: _Fakes) -> None:
    # Route-order regression pin: DELETE /scopes/urls must remove a URL and NOT
    # be swallowed by the /scopes/{scope_id} capture (which would delete a scope
    # named "urls"). Two urls on the scope; removing one keeps the scope alive.
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/b"}))
    await api_keys.remove_scope_url(_req(body={"url": "/a"}))
    assert (await management.get_all_existing_scopes()) == {"/b": "scope-a"}


def test_route_order_urls_matches_before_scope_id(store: _Fakes) -> None:
    # The same pin at the Starlette dispatch layer: with the literal
    # ``/scopes/urls`` route registered BEFORE the ``/scopes/{scope_id}`` capture,
    # a DELETE to ``/scopes/urls`` reaches ``remove_scope_url`` (200, url-removal
    # body) — not ``delete_scope`` with ``scope_id="urls"`` (which would 404). ``/a``
    # is mapped first so the correct handler answers 200 (an unmapped url would itself
    # 404, blurring the discriminator). Seeded directly since this test is sync.
    store.pg.add_route("/a", "scope-a")
    app = Starlette(
        routes=[
            Route("/api/auth/scopes/urls", api_keys.remove_scope_url, methods=["DELETE"]),
            Route("/api/auth/scopes/{scope_id}", api_keys.delete_scope, methods=["DELETE"]),
        ]
    )
    resp = TestClient(app).request("DELETE", "/api/auth/scopes/urls", json={"url": "/a"})
    assert resp.status_code == 200
    assert resp.json()["data"] == {"url": "/a", "emptied_scope": "scope-a", "rewritten_keys": 0}


# -- key CRUD ----------------------------------------------------------------


async def test_create_returns_raw_key_once(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    resp = await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "desc", "scopes": ["scope-a"]}))
    assert resp.status_code == 200
    data = response_data(resp)
    # The raw key is surfaced ONCE, alongside the fresh per-mint fingerprint a caller
    # binds a hook against.
    assert isinstance(data["api_key"], str)
    assert data["api_key"].startswith("sk-")
    assert data["key_fingerprint"]


async def test_create_forwards_policy_data_and_condition_into_stored_policy(store: _Fakes) -> None:
    # The create route forwards the optional policy_data + the condition (its inline jq
    # content and render kwargs) through create_api_key into the stored policy record.
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    resp = await api_keys.create_api_key(
        _req(
            body={
                "user_id": "u1",
                "description": "desc",
                "scopes": ["scope-a"],
                "policy_data": {"limit": 7},
                "condition": {"content": ".context.used < .policy.limit", "kwargs": {"tier": "pro"}},
            }
        )
    )
    assert resp.status_code == 200
    fingerprint = response_data(resp)["key_fingerprint"]
    assert store.pg.policy_body("u1") == {
        "scopes": ["scope-a"],
        "policy_data": {"limit": 7, KEY_FINGERPRINT_CLAIM: fingerprint, OWNER_USER_ID_CLAIM: "test-admin"},
        "condition": {"content": ".context.used < .policy.limit", "kwargs": {"tier": "pro"}},
    }


async def test_create_with_a_disabled_claim_is_400(store: _Fakes) -> None:
    resp = await api_keys.create_api_key(
        _req(body={"user_id": "u1", "description": "d", "scopes": [], "policy_data": {"disabled": True}})
    )
    assert resp.status_code == 400
    assert "'disabled' is not policy content" in response_error(resp)
    assert store.pg.policy("u1") is None


async def test_create_unknown_scope_is_400(store: _Fakes) -> None:
    resp = await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "desc", "scopes": ["ghost"]}))
    assert resp.status_code == 400
    assert "does not exist" in response_error(resp)


async def test_create_with_no_scope_and_no_condition_is_400_and_writes_nothing(store: _Fakes) -> None:
    # A key with neither a scope nor a condition grants nothing, and every door reads such a
    # policy as no key at all (the claim-link door answers "not a valid API key" for it), so
    # the mint refuses it instead of answering 200 for a key no door accepts.
    resp = await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "desc", "scopes": []}))
    assert resp.status_code == 400
    assert response_error(resp) == (
        "an api key needs at least one scope or a condition: a key with neither grants nothing, "
        "and every door treats it as no key"
    )
    assert await management.get_policy_body("u1") is None


async def test_create_with_a_malformed_condition_names_the_field_and_never_the_value(store: _Fakes) -> None:
    resp = await api_keys.create_api_key(
        _req(
            body={
                "user_id": "u1",
                "description": "desc",
                "scopes": ["scope-a"],
                "condition": {"content": ["secret-value"]},
            }
        )
    )
    assert resp.status_code == 400
    assert response_error(resp) == "invalid condition: content: Input should be a valid string"
    assert await management.get_policy_body("u1") is None


# -- claim links -------------------------------------------------------------


async def _mint_key(store: _Fakes) -> str:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    resp = await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))
    return response_data(resp)["api_key"]


async def test_create_claim_link_admin_round_trip(store: _Fakes) -> None:
    raw = await _mint_key(store)
    resp = await api_keys.create_claim_link(_req(body={"api_key": raw}))
    assert resp.status_code == 200
    data = response_data(resp)
    assert data["token"].startswith("clm-")
    assert data["claim_path"] == f"/login#claim={data['token']}"
    assert "expires_at" in data
    # The response NEVER echoes the submitted raw key.
    assert raw not in json.dumps(data)


async def test_create_claim_link_invalid_key_is_400(store: _Fakes) -> None:
    resp = await api_keys.create_claim_link(_req(body={"api_key": "sk-not-real"}))
    assert resp.status_code == 400
    assert response_error(resp) == "not a valid API key"


async def test_create_claim_link_non_owner_is_403(store: _Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.operations._authority import Caller

    raw = await _mint_key(store)

    async def _mallory() -> Caller:
        # A non-admin caller who neither owns nor IS the resolved key.
        return Caller(caller_id="mallory", policy=AccessPolicy(scopes=["read"]), is_admin=False, owner_claim=None)

    monkeypatch.setattr(keys, "resolve_caller", _mallory)
    resp = await api_keys.create_claim_link(_req(body={"api_key": raw}))
    assert resp.status_code == 403


async def test_create_claim_link_for_a_sibling_key_acts_as_the_callers_principal(
    store: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.operations._authority import Caller

    raw = await _mint_key(store)
    owner = store.pg.policy_body("u1")["policy_data"][OWNER_USER_ID_CLAIM]

    async def _sibling_key() -> Caller:
        # A non-admin key of the resolved key's owner, neither the resolved key nor its owner.
        return Caller(caller_id="sibling-key", policy=AccessPolicy(scopes=["read"]), is_admin=False, owner_claim=owner)

    monkeypatch.setattr(keys, "resolve_caller", _sibling_key)
    resp = await api_keys.create_claim_link(_req(body={"api_key": raw}))
    assert resp.status_code == 200


async def test_create_claim_link_missing_api_key_is_400(store: _Fakes) -> None:
    resp = await api_keys.create_claim_link(_req(body={}))
    assert resp.status_code == 400


async def test_create_claim_link_forwards_ttl_seconds(store: _Fakes) -> None:
    # The extractor forwards a body ``ttl_seconds`` end-to-end at the route: the returned
    # expiry must reflect the REQUESTED lifetime, not the settings default.
    from datetime import UTC, datetime, timedelta

    raw = await _mint_key(store)
    requested_ttl = 1234
    assert requested_ttl != S.claim_link_ttl_seconds  # distinct from the default lifetime
    before = datetime.now(UTC)
    resp = await api_keys.create_claim_link(_req(body={"api_key": raw, "ttl_seconds": requested_ttl}))
    assert resp.status_code == 200
    expires_at = datetime.fromisoformat(response_data(resp)["expires_at"])
    lifetime = timedelta(seconds=requested_ttl)
    assert before + lifetime <= expires_at <= datetime.now(UTC) + lifetime


async def test_create_claim_link_over_ceiling_ttl_is_400(store: _Fakes) -> None:
    # An over-ceiling ttl_seconds reaches the store through the ROUTE and is a loud 400.
    raw = await _mint_key(store)
    over = S.claim_link_max_ttl_seconds + 1
    resp = await api_keys.create_claim_link(_req(body={"api_key": raw, "ttl_seconds": over}))
    assert resp.status_code == 400
    assert "exceeds the maximum" in response_error(resp)


@pytest.mark.parametrize("ttl", [True, "30"])
async def test_create_claim_link_non_integer_ttl_is_400(store: _Fakes, ttl: Any) -> None:
    # A bool (an ``int`` subclass, so it would otherwise coerce silently to 1) and a non-int
    # string are both loud 400s carrying an "integer" message, never a silently coerced
    # lifetime. The extractor rejects before the operation runs (so ``api_key`` need not be a
    # live key).
    resp = await api_keys.create_claim_link(_req(body={"api_key": "sk-anything", "ttl_seconds": ttl}))
    assert resp.status_code == 400
    assert "integer" in response_error(resp)


async def test_edit_and_revoke_key(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-b", "url": "/b"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))

    resp = await api_keys.edit_api_key(
        _req(path_params={"user_id": "u1"}, body={"description": "d2", "scopes": ["scope-b"]})
    )
    assert resp.status_code == 200
    assert response_data(resp) == {"user_id": "u1", "updated": True}
    assert store.pg.policy_body("u1")["scopes"] == ["scope-b"]

    resp = await api_keys.revoke_api_key(_req(path_params={"user_id": "u1"}))
    assert resp.status_code == 200
    assert response_data(resp) == {"user_id": "u1", "revoked": True}


async def test_edit_description_only_preserves_policy_and_condition(store: _Fakes) -> None:
    # The Studio Save footgun: the edit dialog sends only {description, scopes}.
    # A description-only edit must PRESERVE the key's policy_data + condition gate
    # rather than silently erasing them (a privilege escalation).
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    create_resp = await api_keys.create_api_key(
        _req(
            body={
                "user_id": "u1",
                "description": "desc",
                "scopes": ["scope-a"],
                "policy_data": {"limit": 7},
                "condition": {"content": ".context.used < .policy.limit", "kwargs": {"tier": "pro"}},
            }
        )
    )
    fingerprint = response_data(create_resp)["key_fingerprint"]

    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"description": "desc2"}))
    assert resp.status_code == 200
    # The description-only edit preserves policy_data (including the immutable fingerprint).
    assert store.pg.policy_body("u1") == {
        "scopes": ["scope-a"],
        "policy_data": {"limit": 7, KEY_FINGERPRINT_CLAIM: fingerprint, OWNER_USER_ID_CLAIM: "test-admin"},
        "condition": {"content": ".context.used < .policy.limit", "kwargs": {"tier": "pro"}},
    }


async def test_edit_scopes_only_preserves_policy_and_condition(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-b", "url": "/b"}))
    await api_keys.create_api_key(
        _req(
            body={
                "user_id": "u1",
                "description": "desc",
                "scopes": ["scope-a"],
                "policy_data": {"limit": 7},
                "condition": _cond("c"),
            }
        )
    )

    minted_fp = store.pg.policy_body("u1")["policy_data"][KEY_FINGERPRINT_CLAIM]

    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"scopes": ["scope-b"]}))
    assert resp.status_code == 200
    policy = store.pg.policy_body("u1")
    assert policy["scopes"] == ["scope-b"]
    assert policy["policy_data"] == {"limit": 7, KEY_FINGERPRINT_CLAIM: minted_fp, OWNER_USER_ID_CLAIM: "test-admin"}
    assert policy["condition"] == _cond_doc("c")


async def test_modify_scopes_round_trip_through_route(store: _Fakes) -> None:
    # The granular scopes door drives the op through the extractor end to end: the new
    # set keeps the stored order, drops the removed scope, and appends the added one.
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-b", "url": "/b"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "desc", "scopes": ["scope-a"]}))

    resp = await api_keys.modify_api_key_scopes(
        _req(path_params={"user_id": "u1"}, body={"add": ["scope-b"], "remove": ["scope-a"]})
    )
    assert resp.status_code == 200
    assert response_data(resp) == {"user_id": "u1", "updated": True, "scopes": ["scope-b"]}
    assert store.pg.policy_body("u1")["scopes"] == ["scope-b"]


_EMPTY_POLICY_EDIT_ERROR = (
    "the edit leaves the policy with neither a scope nor a condition: a policy with neither grants "
    "nothing, and every door treats it as no key; revoke the key instead"
)


async def test_edit_to_no_scope_and_no_condition_is_400_and_writes_nothing(store: _Fakes) -> None:
    # The edit door refuses the same empty policy the mint refuses: a key edited to neither a
    # scope nor a condition would answer 200 here and then read as no key at every door.
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))

    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"scopes": []}))
    assert resp.status_code == 400
    assert response_error(resp) == _EMPTY_POLICY_EDIT_ERROR
    assert store.pg.policy_body("u1")["scopes"] == ["scope-a"]


async def test_modify_scopes_removing_the_last_grant_is_400_and_writes_nothing(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))

    resp = await api_keys.modify_api_key_scopes(_req(path_params={"user_id": "u1"}, body={"remove": ["scope-a"]}))
    assert resp.status_code == 400
    assert response_error(resp) == _EMPTY_POLICY_EDIT_ERROR
    assert store.pg.policy_body("u1")["scopes"] == ["scope-a"]


async def test_modify_scopes_duplicate_within_add_is_400(store: _Fakes) -> None:
    # A scope repeated WITHIN one add list is a malformed request: refuse it loudly rather than
    # append it twice (the stored scope set would then carry the scope duplicated).
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-b", "url": "/b"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "desc", "scopes": ["scope-a"]}))

    resp = await api_keys.modify_api_key_scopes(
        _req(path_params={"user_id": "u1"}, body={"add": ["scope-b", "scope-b"]})
    )
    assert resp.status_code == 400
    assert "scope-b" in response_error(resp)
    assert store.pg.policy_body("u1")["scopes"] == ["scope-a"]


async def test_edit_explicit_null_clears_policy_and_condition(store: _Fakes) -> None:
    # An explicit null in the body IS an intentional clear (distinct from omission).
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(
        _req(
            body={
                "user_id": "u1",
                "description": "desc",
                "scopes": ["scope-a"],
                "policy_data": {"limit": 7},
                "condition": _cond("c"),
            }
        )
    )

    minted_fp = store.pg.policy_body("u1")["policy_data"][KEY_FINGERPRINT_CLAIM]

    resp = await api_keys.edit_api_key(
        _req(path_params={"user_id": "u1"}, body={"policy_data": None, "condition": None})
    )
    assert resp.status_code == 200
    policy = store.pg.policy_body("u1")
    # An explicit clear drops the caller's policy_data but never the server-owned
    # fingerprint: an edit is not a remint, so a bound hook keeps resolving.
    assert policy["policy_data"] == {KEY_FINGERPRINT_CLAIM: minted_fp, OWNER_USER_ID_CLAIM: "test-admin"}
    assert policy["condition"] is None


async def test_edit_condition_only_leaves_policy_data_untouched(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(
        _req(
            body={
                "user_id": "u1",
                "description": "desc",
                "scopes": ["scope-a"],
                "policy_data": {"limit": 7},
            }
        )
    )

    minted_fp = store.pg.policy_body("u1")["policy_data"][KEY_FINGERPRINT_CLAIM]

    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("x")}))
    assert resp.status_code == 200
    policy = store.pg.policy_body("u1")
    assert policy["condition"] == _cond_doc("x")
    assert policy["policy_data"] == {"limit": 7, KEY_FINGERPRINT_CLAIM: minted_fp, OWNER_USER_ID_CLAIM: "test-admin"}


async def test_edit_unknown_user_is_404(store: _Fakes) -> None:
    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "ghost"}, body={"description": "d", "scopes": []}))
    assert resp.status_code == 404


async def test_revoke_unknown_user_is_404(store: _Fakes) -> None:
    resp = await api_keys.revoke_api_key(_req(path_params={"user_id": "ghost"}))
    assert resp.status_code == 404


# -- OIDC-subject identifiers (charset allowlist dropped for Postgres) --------


async def test_oidc_subject_user_id_round_trips_through_routes(store: _Fakes) -> None:
    # Postgres identities are parameterized column values, so a subject containing
    # ``:``/``@``/unicode works natively through the create + edit + revoke routes —
    # the Redis-era charset allowlist is gone.
    await api_keys.add_scope_url(_req(body={"scope_id": "team:read@x", "url": "/a"}))
    resp = await api_keys.create_api_key(
        _req(body={"user_id": "auth0|abc:123", "description": "d", "scopes": ["team:read@x"]})
    )
    assert resp.status_code == 200
    assert store.pg.policy_body("auth0|abc:123")["scopes"] == ["team:read@x"]


# -- malformed bodies --------------------------------------------------------


@pytest.mark.parametrize(
    ("handler", "kwargs"),
    [
        (api_keys.add_scope_url, {"body": {"scope_id": "s"}}),  # missing url
        (api_keys.add_scope_url, {"body": {"url": "/a"}}),  # missing scope_id
        (api_keys.remove_scope_url, {"body": {}}),  # missing url
        (api_keys.create_api_key, {"body": {"description": "d", "scopes": []}}),  # missing user_id
        (api_keys.create_api_key, {"body": {"user_id": "u", "scopes": []}}),  # missing description
        (api_keys.create_api_key, {"body": {"user_id": "u", "description": "d"}}),  # missing scopes
        (api_keys.create_api_key, {"body": [1, 2]}),  # non-object body
        (api_keys.create_api_key, {"body": ValueError("bad json")}),  # invalid JSON
        (api_keys.modify_api_key_scopes, {"path_params": {"user_id": "u1"}, "body": {"add": "read"}}),  # add not a list
        (api_keys.modify_api_key_scopes, {"path_params": {"user_id": "u1"}, "body": {"remove": [1]}}),  # remove non-str
    ],
)
async def test_malformed_body_is_400(store: _Fakes, handler: Any, kwargs: dict) -> None:
    resp = await handler(_req(**kwargs))
    assert resp.status_code == 400


# -- payload read never leaks key material -----------------------------------


async def test_tokens_payload_carries_no_key_material(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    raw = response_data(
        await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "desc", "scopes": ["scope-a"]}))
    )["api_key"]

    resp = await api_keys.list_tokens_payload(_req())
    payload = response_data(resp)
    assert payload[0]["user_id"] == "u1"
    # No raw key and no sha256 hash of it anywhere in the enumerated payload.
    from tai42_kit.utils.data.string_util import hash_api_key

    blob = json.dumps(payload)
    assert raw not in blob
    assert hash_api_key(raw) not in blob


async def test_no_stored_value_contains_the_raw_key(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    raw = response_data(
        await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "desc", "scopes": ["scope-a"]}))
    )["api_key"]
    # Neither the PG policy store nor the Redis identity/context store holds the raw key.
    blob = json.dumps(store.pg.policies) + repr(store.redis._hashes) + repr(store.redis._strings)
    assert raw not in blob


# -- the port's definition of done -------------------------------------------


async def test_created_key_authenticates_and_carries_scopes(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    raw = response_data(
        await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "desc", "scopes": ["scope-a"]}))
    )["api_key"]

    # Present the raw key to the live provider — identity resolves (Redis record).
    identity = await RedisApiKeyProvider(S).validate_token(raw)
    assert identity is not None
    assert identity.user_id == "u1"

    # The live enforcer returns the key's scopes (read from the PG policy store).
    policy = await PolicyEnforcer(S).get_policy("u1")
    assert policy.scopes == ["scope-a"]


async def test_revocation_stops_authentication_next_request(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    raw = response_data(
        await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "desc", "scopes": ["scope-a"]}))
    )["api_key"]
    provider = RedisApiKeyProvider(S)
    assert await provider.validate_token(raw) is not None

    await api_keys.revoke_api_key(_req(path_params={"user_id": "u1"}))
    # The identity record is uncached, so the next read fails to authenticate.
    assert await provider.validate_token(raw) is None


async def test_scope_edit_visible_to_warm_cache_after_version_bump(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-b", "url": "/b"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))

    enforcer = PolicyEnforcer(S)
    # Warm the per-worker cache at the current version.
    assert (await enforcer.get_policy("u1")).scopes == ["scope-a"]

    # Edit the policy straight in the store, WITHOUT bumping the version: the warm cache
    # still serves the stale scopes (proves the cache is actually warm).
    await store_module.access_control_store().update_policy_fields("u1", {"scopes": ["scope-a", "scope-b"]})
    assert (await enforcer.get_policy("u1")).scopes == ["scope-a"]

    # The management writer bumps the version after its write → cross-worker cache miss,
    # the edit is visible immediately without waiting out the ttl.
    await api_key_lifecycle.edit_user_payload("u1", scopes=["scope-b"])
    assert (await enforcer.get_policy("u1")).scopes == ["scope-b"]


# -- AC-policy versioning (store-first write-through + history + rollback) ----


@pytest.fixture(autouse=True)
def _access_control_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on: the key routes manage keys only then; a gate-off test turns it off itself."""
    set_access_control(monkeypatch, enable=True)


@pytest.fixture(autouse=True)
def _admin_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests exercise the key routes' byte-for-byte ADMIN path (the ownership
    matrix is covered in ``test_api_keys_ownership``), so short-circuit the caller
    resolution to a condition-free ``"*"`` admin instead of binding a request contextvar
    and seeding a caller policy per test."""
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.operations._authority import Caller

    async def _admin() -> Caller:
        return Caller(caller_id="test-admin", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    for doors in (capabilities, keys, policy_history):
        monkeypatch.setattr(doors, "resolve_caller", _admin)


@pytest.fixture(autouse=True)
def pg_store(monkeypatch: pytest.MonkeyPatch) -> MemoryVersionedStore:
    """A faithful in-memory generic store standing in for the durable PG version
    history, injected as the doors' ``ac_policy_store`` factory so the
    store-first write-through orchestration is exercised end to end against it.

    Autouse so every key-create/edit route in this module records its policy version
    against the in-memory store instead of reaching for a real Postgres pool. The store
    is reported CONFIGURED so the policy-history routes take their store-backed path
    rather than the store-less short-circuit."""
    mem = MemoryVersionedStore()
    for doors in (ownership, policy_history):
        monkeypatch.setattr(doors, "ac_policy_store", lambda: AcPolicyStore(mem))
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    return mem


def _cond(jq: str) -> dict:
    """A templated-text condition body carrying inline jq ``content`` (the HTTP shape)."""
    return {"content": jq}


def _cond_doc(jq: str) -> dict:
    """The stored form of an inline-jq condition — a ``TemplatedText`` dump."""
    return {"content": jq}


async def _seed_key(store: _Fakes, *, condition: str) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(
        _req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"], "condition": _cond(condition)})
    )


async def test_first_policy_write_creates_version_one(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    # The first policy write for a fresh user_id must ``create`` version 1 — a uniform
    # ``save_version`` would raise DocumentNotFoundError. No error surfaces (200).
    await _seed_key(store, condition="a")
    doc = pg_store.docs[("ac_policy", "u1")]
    assert doc["active"] == 1
    assert list(doc["versions"]) == [1]
    assert doc["versions"][1][0]["condition"] == _cond_doc("a")


async def test_policy_edit_is_store_first_then_history_and_bumps(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    await _seed_key(store, condition="a")
    version_before = int(store.redis._strings[S.policy_version_key])

    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))
    assert resp.status_code == 200

    # The enforced store (the authority) holds the new condition.
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("b")
    # PG history appended v2 and advanced the active pointer.
    doc = pg_store.docs[("ac_policy", "u1")]
    assert doc["active"] == 2
    assert doc["versions"][2][0]["condition"] == _cond_doc("b")
    # The version key was bumped so sibling-worker enforcer caches invalidate.
    assert int(store.redis._strings[S.policy_version_key]) > version_before
    # Enforcement reads the store, seeing the new condition.
    assert (await PolicyEnforcer(S).get_policy("u1")).condition == TemplatedText(content="b")


async def test_description_only_edit_does_not_pollute_history(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    # A description-only edit re-writes an identical policy record; history must not
    # gain a duplicate version.
    await _seed_key(store, condition="a")
    before = store.pg.policy_body("u1")
    await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"description": "d2"}))
    assert await RedisApiKeyProvider(S).list_identities() == [("u1", "d2")]
    assert store.pg.policy_body("u1") == before
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1]


@pytest.fixture
def provider(store: _Fakes) -> SpyApiKeyProvider:
    """A stand-in for the sole identity provider, whose description write a test can watch or fail."""
    spy = SpyApiKeyProvider()
    install_sole_identity_provider(spy)
    return spy


async def test_an_edit_s_description_is_written_once_the_policy_is_committed_and_recorded(
    store: _Fakes, provider: SpyApiKeyProvider, pg_store: MemoryVersionedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_key(store, condition="a")
    version_before = store.redis.policy_version()
    write = provider.update_description
    seen: list[dict[str, Any]] = []

    async def _watch(user_id: str, description: str) -> bool:
        seen.append(
            {
                "open transactions": store.pg.open_transactions,
                "condition": store.pg.policy_body("u1")["condition"],
                "bumped": store.redis.policy_version() > version_before,
                "history": list(pg_store.docs[("ac_policy", "u1")]["versions"]),
            }
        )
        return await write(user_id, description)

    monkeypatch.setattr(provider, "update_description", _watch)
    resp = await api_keys.edit_api_key(
        _req(path_params={"user_id": "u1"}, body={"description": "d2", "condition": _cond("b")})
    )
    assert resp.status_code == 200
    assert seen == [{"open transactions": 0, "condition": _cond_doc("b"), "bumped": True, "history": [1, 2]}]
    assert provider.identities == {"u1": "d2"}


async def test_an_identity_record_lost_while_the_edit_runs_is_409_with_the_policy_landed(
    store: _Fakes, provider: SpyApiKeyProvider, pg_store: MemoryVersionedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_key(store, condition="a")
    write = provider.update_description

    async def _lost(user_id: str, description: str) -> bool:
        provider.identities.clear()
        return await write(user_id, description)

    monkeypatch.setattr(provider, "update_description", _lost)
    edit = {"description": "d2", "condition": _cond("b")}
    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body=edit))
    assert resp.status_code == 409
    assert response_error(resp) == (
        "user id 'u1' lost its identity record while the edit ran: the description is not saved, "
        "the rest of the edit was; send the edit again to see what the key takes now"
    )
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("b")
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1, 2]

    again = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body=edit))
    minted = await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))
    assert again.status_code == 400
    assert response_error(again) == response_error(minted)
    assert "orphaned policy row" in response_error(again)


async def test_an_edit_whose_description_write_fails_is_completed_by_the_same_edit(
    store: _Fakes, provider: SpyApiKeyProvider, pg_store: MemoryVersionedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_key(store, condition="a")
    edit = {"description": "d2", "condition": _cond("b")}

    async def _down(_user_id: str, _description: str) -> bool:
        raise ConnectionError("identity store down")

    with monkeypatch.context() as down:
        down.setattr(provider, "update_description", _down)
        with pytest.raises(ConnectionError, match="identity store down"):
            await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body=edit))
    assert provider.identities == {"u1": "d"}
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("b")
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1, 2]

    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body=edit))
    assert resp.status_code == 200
    assert provider.identities == {"u1": "d2"}
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("b")
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1, 2]


async def test_a_key_s_description_edit_never_enumerates_the_identities(
    store: _Fakes, provider: SpyApiKeyProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_key(store, condition="a")

    async def _damaged_stranger() -> list[tuple[str, str]]:
        raise ValueError("identity record for user id 'u2' carries no owner claim")

    monkeypatch.setattr(provider, "list_identities", _damaged_stranger)
    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"description": "d2"}))
    assert resp.status_code == 200
    assert provider.identities == {"u1": "d2"}


async def test_a_fault_of_the_identity_store_at_the_check_propagates_with_nothing_written(
    store: _Fakes, provider: SpyApiKeyProvider, pg_store: MemoryVersionedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_key(store, condition="a")

    async def _fault(_user_id: str) -> bool:
        raise ValueError("unreadable identity record")

    monkeypatch.setattr(provider, "has_identity", _fault)
    with pytest.raises(ValueError, match=r"^unreadable identity record$"):
        await api_keys.edit_api_key(
            _req(path_params={"user_id": "u1"}, body={"description": "d2", "condition": _cond("b")})
        )
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("a")
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1]


@pytest.mark.parametrize("description", [None, ""])
async def test_the_operation_refuses_an_empty_description_with_nothing_written(
    store: _Fakes, provider: SpyApiKeyProvider, pg_store: MemoryVersionedStore, description: str | None
) -> None:
    await _seed_key(store, condition="a")
    with pytest.raises(BadRequestError, match=r"^invalid edit: description: "):
        await keys.edit_api_key("u1", {"description": description, "condition": TemplatedText(content="b")})
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("a")
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1]
    assert provider.description_calls == []


async def test_an_edit_refused_by_the_policy_leaves_the_description(
    store: _Fakes, provider: SpyApiKeyProvider, pg_store: MemoryVersionedStore
) -> None:
    await _seed_key(store, condition="a")
    resp = await api_keys.edit_api_key(
        _req(path_params={"user_id": "u1"}, body={"description": "d2", "scopes": ["ghost"]})
    )
    assert resp.status_code == 400
    assert provider.identities == {"u1": "d"}
    assert provider.description_calls == []
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1]


async def test_an_edit_of_the_policy_alone_needs_no_identity_provider(store: _Fakes) -> None:
    await _seed_key(store, condition="a")
    registry.reset_registry()
    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))
    assert resp.status_code == 200
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("b")


def _lose_identity(store: _Fakes, user_id: str) -> None:
    """Drop ``user_id``'s identity record and its reverse lookup, as an identity store flush does."""
    hashed = store.redis._strings.pop(f"ac:management:key:{user_id}")
    del store.redis._hashes[f"ac:key:{hashed}"]


async def test_edit_describing_an_orphaned_key_is_400_with_nothing_written(
    store: _Fakes, pg_store: MemoryVersionedStore
) -> None:
    await _seed_key(store, condition="a")
    _lose_identity(store, "u1")
    before = store.pg.policy_body("u1")
    version_before = store.redis.policy_version()
    minted = await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))

    resp = await api_keys.edit_api_key(
        _req(path_params={"user_id": "u1"}, body={"description": "d2", "condition": _cond("b")})
    )
    assert resp.status_code == 400
    assert response_error(resp) == response_error(minted)
    assert "orphaned policy row" in response_error(resp)
    assert store.pg.policy_body("u1") == before
    assert store.redis.policy_version() == version_before
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1]


async def test_edit_of_an_orphaned_key_s_policy_alone_lands_and_is_recorded(
    store: _Fakes, pg_store: MemoryVersionedStore
) -> None:
    await _seed_key(store, condition="a")
    _lose_identity(store, "u1")
    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))
    assert resp.status_code == 200
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("b")
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1, 2]


async def test_edit_describing_a_principal_s_own_id_is_400_naming_the_principals_door(
    store: _Fakes, pg_store: MemoryVersionedStore
) -> None:
    before = store.pg.policy_body("test-admin")
    resp = await api_keys.edit_api_key(
        _req(path_params={"user_id": "test-admin"}, body={"description": "d", "policy_data": {"tier": "x"}})
    )
    assert resp.status_code == 400
    assert "is not an api key" in response_error(resp)
    assert "principals door" in response_error(resp)
    assert "orphaned" not in response_error(resp)
    assert store.pg.policy_body("test-admin") == before
    assert GUARD_LOCK_SQL not in store.pg.executed
    assert ("ac_policy", "test-admin") not in pg_store.docs


async def test_policy_version_history_lists_from_pg(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    await _seed_key(store, condition="a")
    await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))

    resp = await api_keys.list_policy_versions(_req(path_params={"user_id": "u1"}))
    assert resp.status_code == 200
    versions = response_data(resp)
    assert [v["version"] for v in versions] == [1, 2]
    assert [v["is_current"] for v in versions] == [False, True]
    assert versions[0]["body"]["condition"] == _cond_doc("a")
    assert versions[1]["body"]["condition"] == _cond_doc("b")


async def test_policy_version_history_absent_is_404(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    resp = await api_keys.list_policy_versions(_req(path_params={"user_id": "ghost"}))
    assert resp.status_code == 404


async def test_policy_rollback_restores_store_first_and_bumps(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    await _seed_key(store, condition="a")
    await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))  # v2 active
    version_before = int(store.redis._strings[S.policy_version_key])

    resp = await api_keys.rollback_policy(_req(path_params={"user_id": "u1"}, body={"version": 1}))
    assert resp.status_code == 200
    assert response_data(resp) == {"user_id": "u1", "active_version": 1}

    # Target version body written back to the enforced store (the authority).
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("a")
    # PG history pointer advanced to the rolled-back version.
    assert pg_store.docs[("ac_policy", "u1")]["active"] == 1
    # Version key bumped so enforcement follows on cache invalidation.
    assert int(store.redis._strings[S.policy_version_key]) > version_before
    assert (await PolicyEnforcer(S).get_policy("u1")).condition == TemplatedText(content="a")


async def test_route_edit_busts_a_warm_enforcer_cache(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    # The generic warm-cache test drives ``bump_policy_version`` directly; this pins that
    # the EDIT ROUTE's OWN bump busts a warm sibling enforcer. Warm the SAME enforcer at v1,
    # mutate through the route, and it must return the new condition — no fresh enforcer, no
    # ttl wait — proving the route (not just a manual bump) invalidates a warm cache.
    await _seed_key(store, condition="a")
    enforcer = PolicyEnforcer(S)
    assert (await enforcer.get_policy("u1")).condition == TemplatedText(content="a")  # warm the per-worker cache

    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))
    assert resp.status_code == 200

    # The route's bump forced the warm cache to re-read the store (the authority) at once.
    assert (await enforcer.get_policy("u1")).condition == TemplatedText(content="b")


async def test_route_rollback_busts_a_warm_enforcer_cache(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    # Same pin for the ROLLBACK route: warm at the post-edit version, roll back through the
    # route, and the SAME warm enforcer serves the rolled-back body immediately.
    await _seed_key(store, condition="a")  # v1
    await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))  # v2 active
    enforcer = PolicyEnforcer(S)
    assert (await enforcer.get_policy("u1")).condition == TemplatedText(content="b")  # warm at the current version

    resp = await api_keys.rollback_policy(_req(path_params={"user_id": "u1"}, body={"version": 1}))
    assert resp.status_code == 200

    # The rollback route's bump busts the same warm cache — it now serves the prior version.
    assert (await enforcer.get_policy("u1")).condition == TemplatedText(content="a")


async def test_policy_rollback_absent_version_is_404(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    await _seed_key(store, condition="a")
    resp = await api_keys.rollback_policy(_req(path_params={"user_id": "u1"}, body={"version": 99}))
    assert resp.status_code == 404


async def test_edit_store_failure_raises_history_untouched_key_intact(
    store: _Fakes, pg_store: MemoryVersionedStore
) -> None:
    # A forced enforced-store failure on an EDIT must raise (not be swallowed), leave the
    # history untouched (no version appended, pointer not advanced), and — because the
    # write ran inside a transaction — leave the stored policy intact.
    await _seed_key(store, condition="a")
    policy_before = store.pg.policy_body("u1")

    store.pg.fault = ("UPDATE access_control_policies SET scopes", RuntimeError("pg down"))
    with pytest.raises(RuntimeError, match="pg down"):
        await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))

    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1]
    assert pg_store.docs[("ac_policy", "u1")]["active"] == 1
    assert store.pg.policy_body("u1") == policy_before


async def test_rollback_store_failure_raises_pointer_not_advanced(
    store: _Fakes, pg_store: MemoryVersionedStore
) -> None:
    await _seed_key(store, condition="a")
    await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))  # v2 active
    policy_before = store.pg.policy_body("u1")

    store.pg.fault = ("UPDATE access_control_policies SET scopes", RuntimeError("pg down"))
    with pytest.raises(RuntimeError, match="pg down"):
        await api_keys.rollback_policy(_req(path_params={"user_id": "u1"}, body={"version": 1}))

    # Store-first order means the history pointer never advanced and the key is intact.
    assert pg_store.docs[("ac_policy", "u1")]["active"] == 2
    assert store.pg.policy_body("u1") == policy_before


async def test_edit_history_failure_still_bumps_and_raises(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    # The cache-buster bump runs BEFORE the durable history append, so a history-store
    # outage during a policy tightening raises loudly YET still invalidates enforcer
    # caches: the authoritative body is enforced immediately, never a stale looser policy.
    await _seed_key(store, condition="a")  # v1 recorded
    version_before = int(store.redis._strings[S.policy_version_key])

    async def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("history down")

    # Fail the durable audit append (create-or-append → save_version on the 2nd write).
    pg_store.save_version = boom  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="history down"):
        await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))

    # The enforced store holds the tightened condition, and the cache-buster WAS bumped
    # so every worker re-reads it at once — enforcement follows despite the failed audit.
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("b")
    assert int(store.redis._strings[S.policy_version_key]) > version_before
    # The history pointer never advanced past v1 (the append never landed).
    assert pg_store.docs[("ac_policy", "u1")]["active"] == 1
    assert (await PolicyEnforcer(S).get_policy("u1")).condition == TemplatedText(content="b")


async def test_revoke_preserves_history_and_recreate_resumes(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    await _seed_key(store, condition="a")  # v1
    await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))  # v2

    await api_keys.revoke_api_key(_req(path_params={"user_id": "u1"}))
    # Revoke clears the key record + enforced policy + context; the version HISTORY persists.
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1, 2]

    # Re-creating the same user_id RESUMES history — the next write is a save_version
    # (v3), never a fresh version 1.
    resp = await api_keys.create_api_key(
        _req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"], "condition": _cond("c")})
    )
    assert resp.status_code == 200
    doc = pg_store.docs[("ac_policy", "u1")]
    assert sorted(doc["versions"]) == [1, 2, 3]
    assert doc["active"] == 3
    assert doc["versions"][3][0]["condition"] == _cond_doc("c")


async def test_scope_delete_cascade_records_policy_version(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    # Deleting a scope cascades it out of a referencing key's enforced policy; that
    # rewrite must be recorded as a new PG version so ``is_current`` stays honest
    # against enforcement — otherwise a rollback to the (stale) current version would
    # silently re-grant the removed scope.
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-b", "url": "/b"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a", "scope-b"]}))
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1]  # v1 from create

    resp = await api_keys.delete_scope(_req(path_params={"scope_id": "scope-a"}))
    assert resp.status_code == 200

    # The enforced store stripped scope-a from the policy.
    assert store.pg.policy_body("u1")["scopes"] == ["scope-b"]
    # A new PG version recorded the stripped body, so is_current now matches the store.
    doc = pg_store.docs[("ac_policy", "u1")]
    assert doc["active"] == 2
    assert doc["versions"][2][0]["scopes"] == ["scope-b"]


async def test_remove_url_cascade_records_policy_version(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    # Removing a scope's LAST url cascades the same way; the rewrite is versioned too.
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))
    assert list(pg_store.docs[("ac_policy", "u1")]["versions"]) == [1]

    resp = await api_keys.remove_scope_url(_req(body={"url": "/a"}))
    assert resp.status_code == 200
    assert store.pg.policy_body("u1")["scopes"] == []
    doc = pg_store.docs[("ac_policy", "u1")]
    assert doc["active"] == 2
    assert doc["versions"][2][0]["scopes"] == []


# -- validate-condition (fail-closed jq guard, never persists) ---------------


async def test_validate_condition_valid_ok(bound_app: Any) -> None:
    resp = await api_keys.validate_condition(_req(body={"condition": _cond(".policy.limit")}))
    assert resp.status_code == 200
    assert response_data(resp) == {"ok": True, "result": None}


async def test_validate_condition_broken_is_400_with_message(bound_app: Any) -> None:
    resp = await api_keys.validate_condition(_req(body={"condition": _cond(".(")}))
    assert resp.status_code == 400
    # The jq compiler's own message is surfaced VERBATIM (not a generic placeholder), so
    # the author can see exactly what is wrong and fix the lock-out condition.
    error = response_error(resp)
    assert "syntax error" in error
    assert "jq" in error


async def test_validate_condition_both_set_is_400(bound_app: Any) -> None:
    # A templated text takes inline ``content`` OR a stored ``id``, never both; the door
    # rejects the invalid document.
    resp = await api_keys.validate_condition(_req(body={"condition": {"content": ".a", "id": "x"}}))
    assert resp.status_code == 400
    assert "not both" in response_error(resp)


async def test_validate_condition_renders_named_template_by_id(bound_app: Any) -> None:
    # Named-template mode: the condition names a stored template by ``id`` (+ kwargs) with NO
    # inline content. The route renders it via the template manager exactly as enforcement
    # (render_templated_text), compiles the rendered expression, and reports ok. Pins the
    # stored-id branch, not just inline.
    async def render_template(text: Any, locale: Any = None) -> str:
        assert text.content is None
        assert text.id == "ac_quota"
        assert text.kwargs == {"limit": 5}
        return ".policy.limit > .context.used"

    bound_app.storage.resource_manager.render_templated_text = render_template
    resp = await api_keys.validate_condition(_req(body={"condition": {"id": "ac_quota", "kwargs": {"limit": 5}}}))
    assert resp.status_code == 200
    assert response_data(resp) == {"ok": True, "result": None}


async def test_validate_condition_sample_eval_returns_boolean(bound_app: Any) -> None:
    resp = await api_keys.validate_condition(
        _req(
            body={
                "condition": _cond(".policy.limit > .context.used"),
                "sample_context": {"policy": {"limit": 5}, "context": {"used": 3}},
            }
        )
    )
    assert resp.status_code == 200
    assert response_data(resp) == {"ok": True, "result": True}


async def test_validate_condition_sample_eval_deny_returns_false(bound_app: Any) -> None:
    # The DENY direction: a sample that fails the condition returns result=False, mirroring
    # enforcement's allow-ONLY-on-exact-True rule. Pins the deny outcome (all other sample
    # tests assert True/None), so a regression that flipped the allow/deny result is caught.
    resp = await api_keys.validate_condition(
        _req(
            body={
                "condition": _cond(".policy.limit > .context.used"),
                "sample_context": {"policy": {"limit": 3}, "context": {"used": 5}},
            }
        )
    )
    assert resp.status_code == 200
    assert response_data(resp) == {"ok": True, "result": False}


async def test_validate_condition_sample_eval_truthy_non_bool_denies(bound_app: Any) -> None:
    # The load-bearing ``is True`` coercion: enforcement allows ONLY on exact ``True``, so a
    # truthy NON-boolean jq output (here a number) must surface as result=False, never leak
    # the raw value into the ``bool | null`` result. Dropping the ``is True`` coercion (bare
    # ``.first()``) would return the number and fail this — pinning the coercion.
    resp = await api_keys.validate_condition(
        _req(body={"condition": _cond(".policy.limit"), "sample_context": {"policy": {"limit": 7}}})
    )
    assert resp.status_code == 200
    assert response_data(resp) == {"ok": True, "result": False}


async def test_validate_condition_configured_but_renders_empty_is_400(bound_app: Any) -> None:
    # A configured condition that renders to an EMPTY string denies at enforcement
    # (fail-closed lock-out), so the guard must reject it loudly rather than report
    # ``ok`` and let a lock-out condition be saved.
    async def render_empty(text: Any, locale: Any = None) -> str:
        return ""

    bound_app.storage.resource_manager.render_templated_text = render_empty
    resp = await api_keys.validate_condition(_req(body={"condition": _cond(".policy.limit")}))
    assert resp.status_code == 400
    assert "lock the key out" in response_error(resp)


async def test_validate_condition_present_but_empty_string_is_400(bound_app: Any) -> None:
    # A PRESENT-but-empty condition (``""``) is "configured" at enforcement (which
    # tests ``is not None``) and denies as configured-but-empty. The guard mirrors
    # that exactly, so an empty-string condition is a loud 400, never a false ok — a
    # truthiness ``bool("")`` test would have wrongly green-lit this lock-out input.
    resp = await api_keys.validate_condition(_req(body={"condition": {"content": ""}}))
    assert resp.status_code == 400
    assert "lock the key out" in response_error(resp)


async def test_validate_condition_that_does_not_render_as_authored_is_400(bound_app: Any) -> None:
    async def _refuse(text: Any, locale: Any = None) -> str:
        raise TemplateBodyError("is not a renderable template: division by zero")

    bound_app.storage.resource_manager.render_templated_text = _refuse
    resp = await api_keys.validate_condition(_req(body={"condition": _cond("{{ 1 / 0 }}")}))
    assert resp.status_code == 400
    assert response_error(resp) == "is not a renderable template: division by zero"


@pytest.mark.parametrize(
    "fault", [RuntimeError("resource manager down"), ConnectionError("store down"), ValueError("manager bug")]
)
async def test_validate_condition_infra_error_propagates_as_500(bound_app: Any, fault: Exception) -> None:
    # A fault while rendering that is not the author's (an unconfigured resource manager, a
    # storage outage, the manager's own bug) propagates as itself, never masked as a 400.
    async def _boom(text: Any, locale: Any = None) -> str:
        raise fault

    bound_app.storage.resource_manager.render_templated_text = _boom
    with pytest.raises(type(fault)) as caught:
        await api_keys.validate_condition(_req(body={"condition": _cond(".policy.limit")}))
    assert caught.value is fault


async def test_validate_condition_never_persists(store: _Fakes, bound_app: Any) -> None:
    # Compiling/evaluating a condition must never write any store — a broken
    # condition can never reach enforcement from the validate path.
    policies_before = [dict(row) for row in store.pg.policies]
    await api_keys.validate_condition(_req(body={"condition": _cond(".policy.limit")}))
    assert store.pg.policies == policies_before
    assert store.pg.routes == []
    assert store.redis._hashes == {}
    assert store.redis._strings == {}


# -- optional-field type guards + edit/rollback error branches ---------------


async def test_add_scope_url_non_string_pattern_400(store: _Fakes) -> None:
    resp = await api_keys.add_scope_url(_req(body={"scope_id": "s", "url": "/a", "pattern": 123}))
    assert resp.status_code == 400
    assert "pattern" in response_error(resp)


async def test_create_non_dict_policy_data_400(store: _Fakes) -> None:
    resp = await api_keys.create_api_key(
        _req(body={"user_id": "u1", "description": "d", "scopes": [], "policy_data": 123})
    )
    assert resp.status_code == 400
    assert "policy_data" in response_error(resp)


async def test_edit_condition_by_stored_id_written(
    store: _Fakes, pg_store: MemoryVersionedStore, acl_store: InMemoryTextStorage
) -> None:
    acl_store.items["quota"] = ".context.used < 3"
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))
    resp = await api_keys.edit_api_key(
        _req(path_params={"user_id": "u1"}, body={"condition": {"id": "quota", "kwargs": {"tier": "pro"}}})
    )
    assert resp.status_code == 200
    policy = store.pg.policy_body("u1")
    assert policy["condition"] == {"id": "quota", "kwargs": {"tier": "pro"}}


async def test_edit_empty_description_is_400(store: _Fakes) -> None:
    # ``description`` is a required identity field: an empty value is a loud 400, so
    # it can be changed but never cleared.
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))
    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"description": ""}))
    assert resp.status_code == 400
    assert "description" in response_error(resp)


async def test_edit_unknown_scope_is_400(store: _Fakes) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))
    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"scopes": ["ghost"]}))
    assert resp.status_code == 400
    assert "does not exist" in response_error(resp)


async def test_rollback_non_integer_version_400(store: _Fakes) -> None:
    resp = await api_keys.rollback_policy(_req(path_params={"user_id": "u1"}, body={"version": "x"}))
    assert resp.status_code == 400
    assert "integer" in response_error(resp)


async def test_rollback_no_live_key_is_404(store: _Fakes, pg_store: MemoryVersionedStore) -> None:
    # The PG version history survives a revoke, but with no live key the store restore
    # returns None — a rollback surfaces a loud 404 rather than resurrecting a revoked key.
    await _seed_key(store, condition="a")  # v1
    await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))  # v2
    await api_keys.revoke_api_key(_req(path_params={"user_id": "u1"}))
    resp = await api_keys.rollback_policy(_req(path_params={"user_id": "u1"}, body={"version": 1}))
    assert resp.status_code == 404
    assert "not found" in response_error(resp)


async def test_record_policy_version_does_not_reread_store(
    store: _Fakes, pg_store: MemoryVersionedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The audit record is the exact body the mutation committed and returned — it is
    # NOT re-read from the store (which would let two concurrent A→B edits both read B
    # and drop A's version). Break ``get_policy_body`` loudly; create must still record.
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))

    async def _boom(_user_id: str) -> None:
        raise AssertionError("audit must not re-read the store via get_policy_body")

    monkeypatch.setattr(management, "get_policy_body", _boom)
    resp = await api_keys.create_api_key(_req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"]}))
    assert resp.status_code == 200
    assert pg_store.docs[("ac_policy", "u1")]["versions"][1][0]["scopes"] == ["scope-a"]


async def test_remove_unmapped_url_is_404(store: _Fakes) -> None:
    # A url that was never mapped must 404 (a typo'd unmap is not a silent success),
    # matching the surface's other not-found behavior.
    resp = await api_keys.remove_scope_url(_req(body={"url": "/never-mapped"}))
    assert resp.status_code == 404
    assert "not mapped" in response_error(resp)


async def test_delete_public_marker_scope_is_400(store: _Fakes) -> None:
    resp = await api_keys.delete_scope(_req(path_params={"scope_id": S.public_resource_id}))
    assert resp.status_code == 400
    assert "public marker" in response_error(resp)


async def test_delete_universal_scope_is_400(store: _Fakes) -> None:
    resp = await api_keys.delete_scope(_req(path_params={"scope_id": "*"}))
    assert resp.status_code == 400
    assert "universal grant" in response_error(resp)


async def test_validate_condition_malformed_body_400(bound_app: Any) -> None:
    resp = await api_keys.validate_condition(_req(body={"condition": 123}))
    assert resp.status_code == 400
    assert "condition" in response_error(resp)


async def test_validate_condition_malformed_sample_context_names_each_field_and_never_the_value(bound_app: Any) -> None:
    resp = await api_keys.validate_condition(
        _req(body={"condition": _cond("."), "sample_context": {"sub": 5, "scopes": "secret-value"}})
    )
    assert resp.status_code == 400
    assert response_error(resp) == (
        "invalid sample_context: sub: Input should be a valid string; scopes: Input should be a valid list"
    )


# -- a name with a slash is one encoded segment of the address ---------------


def _served_key_routes() -> Starlette:
    """The key and scope doors as the process serves them, on the routes the router registers."""
    from tai42_skeleton.app.http import _fastmcp_route_table
    from tai42_skeleton.app.instance import app

    table = _fastmcp_route_table(app._fast_mcp)
    assert table is not None
    return Starlette(routes=[route for route in table if getattr(route, "path", "").startswith("/api/auth/")])


@pytest.fixture
async def key_client(store: _Fakes) -> AsyncIterator[httpx.AsyncClient]:
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    async with app.app_context(Manifest.model_validate({})):
        transport = httpx.ASGITransport(app=_served_key_routes())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


async def test_a_key_whose_user_id_holds_a_slash_is_edited_and_revoked_at_its_encoded_address(
    store: _Fakes, pg_store: MemoryVersionedStore, key_client: httpx.AsyncClient
) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-b", "url": "/b"}))
    await api_keys.create_api_key(_req(body={"user_id": "ci/deploy", "description": "d", "scopes": ["scope-a"]}))
    address = "/api/auth/api-keys/ci%2Fdeploy"

    edited = await key_client.put(address, json={"scopes": ["scope-b"]})
    assert (edited.status_code, edited.json()) == (200, {"data": {"user_id": "ci/deploy", "updated": True}})
    rescoped = await key_client.post(f"{address}/scopes", json={"add": ["scope-a"]})
    assert rescoped.json()["data"]["scopes"] == ["scope-b", "scope-a"]
    history = await key_client.get(f"{address}/policy/versions")
    assert [row["version"] for row in history.json()["data"]] == [1, 2, 3]
    rolled_back = await key_client.post(f"{address}/policy/rollback", json={"version": 1})
    assert rolled_back.status_code == 200
    assert store.pg.policy_body("ci/deploy")["scopes"] == ["scope-a"]
    revoked = await key_client.delete(address)
    assert (revoked.status_code, revoked.json()) == (200, {"data": {"user_id": "ci/deploy", "revoked": True}})
    assert store.pg.policy("ci/deploy") is None


async def test_a_scope_whose_name_holds_a_slash_is_deleted_at_its_encoded_address(
    store: _Fakes, key_client: httpx.AsyncClient
) -> None:
    await api_keys.add_scope_url(_req(body={"scope_id": "team/read", "url": "/a"}))
    deleted = await key_client.delete("/api/auth/scopes/team%2Fread")
    assert deleted.status_code == 200
    assert deleted.json()["data"]["scope_id"] == "team/read"
    assert await management.get_all_existing_scopes() == {}


@pytest.mark.parametrize(
    ("method", "path"),
    [("PUT", "/api/auth/api-keys/ci%2Fdeploy"), ("DELETE", "/api/auth/scopes/team%2Fread")],
)
async def test_the_access_decision_reads_the_encoded_address_as_the_door_it_is(
    key_client: httpx.AsyncClient, method: str, path: str
) -> None:
    from tai42_skeleton.access_control.path_canon import canonicalize_path
    from tai42_skeleton.access_control.role_gate import resolve_route_meta

    meta = resolve_route_meta(canonicalize_path(path), method)
    assert meta is not None
    assert meta.path in ("/api/auth/api-keys/{user_id}", "/api/auth/scopes/{scope_id}")


# -- route catalog (GET /api/auth/routes) ------------------------------------


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Callable[[object], None]:
    """Make an app the one the live generation serves its requests from: the booted one, or one of its own."""
    served: list[object] = []

    def _serve(surface: object) -> None:
        served.append(surface)
        epoch = epoch_module.current_epoch_or_none()
        if epoch is None:
            epoch = epoch_module.Epoch(number=0)
            monkeypatch.setattr(epoch_module, "_current", epoch)
        epoch.record_serving_surface(surface)

    return _serve


async def test_list_routes_in_a_process_that_serves_no_routes_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(epoch_module, "_current", None)
    resp = await api_keys.list_routes(_req())
    assert resp.status_code == 500
    assert response_error(resp) == "this process serves no HTTP routes, so it has none to list"


async def test_list_routes_catalogs_route_table(
    monkeypatch: pytest.MonkeyPatch, serve: Callable[[object], None]
) -> None:
    # A hand-built Starlette app with a GET route, a multi-method route, an unmapped
    # route, and a Mount. The catalog excludes the Mount, strips HEAD, sorts by path,
    # and reports each route's mapping (scope / public marker / null).
    from starlette.applications import Starlette
    from starlette.routing import Mount, Route

    async def _h(request: Request) -> Response:
        return Response()

    marker = S.public_resource_id
    hand_built = Starlette(
        routes=[
            Route("/api/z", _h, methods=["GET"]),
            Route("/api/a", _h, methods=["POST", "GET"]),
            Route("/api/n", _h, methods=["GET"]),
            Mount("/app", app=Starlette()),
        ]
    )

    async def _mappings() -> dict[str, str]:
        return {"/api/z": "scope-x", "/api/a": marker}

    monkeypatch.setattr(management, "get_all_route_mappings", _mappings)
    serve(hand_built)
    resp = await api_keys.list_routes(_req())
    assert resp.status_code == 200
    data = response_data(resp)
    # Sorted by path, Mount excluded (three Route entries, no /app).
    assert [e["path"] for e in data] == ["/api/a", "/api/n", "/api/z"]
    # HEAD stripped, multi-method sorted, mapped = public marker. These synthetic paths
    # are not registered routes, so the metadata join attaches empty tags/summary and a
    # null action (a real registered route carries its own tags/summary/action).
    assert data[0] == {
        "path": "/api/a",
        "methods": ["GET", "POST"],
        "mapped": marker,
        "tags": [],
        "summary": "",
        "action": None,
        "role_reach": None,
        "declared_public": False,
    }
    # The unassigned-routes bucket: no mapping → null.
    assert data[1] == {
        "path": "/api/n",
        "methods": ["GET"],
        "mapped": None,
        "tags": [],
        "summary": "",
        "action": None,
        "role_reach": None,
        "declared_public": False,
    }
    # A scope-mapped route reports its scope id.
    assert data[2] == {
        "path": "/api/z",
        "methods": ["GET"],
        "mapped": "scope-x",
        "tags": [],
        "summary": "",
        "action": None,
        "role_reach": None,
        "declared_public": False,
    }


async def test_list_routes_raises_on_unclassified_entry(
    monkeypatch: pytest.MonkeyPatch, serve: Callable[[object], None]
) -> None:
    # A route-table entry that is neither Route nor Mount must raise loudly — never a
    # silent skip (a new starlette routing type has to be classified here).
    class _Weird: ...

    class _App:
        routes: ClassVar[list[object]] = [_Weird()]

    async def _mappings() -> dict[str, str]:
        return {}

    monkeypatch.setattr(management, "get_all_route_mappings", _mappings)
    app = _App()
    serve(app)
    with pytest.raises(TypeError, match="unclassified"):
        await api_keys.list_routes(_req())


async def test_list_routes_joins_the_committed_generation_s_metadata(
    monkeypatch: pytest.MonkeyPatch, route_registry_restored: None, serve: Callable[[object], None]
) -> None:
    # A generation still being built re-records a served route with other tags: the catalogue
    # keeps describing the route as the committed generation serves it until that build commits.
    from tai42_skeleton.app.route_registry.registry import route_registry

    async def _h(request: Request) -> Response:
        return Response()

    async def _mappings() -> dict[str, str]:
        return {}

    monkeypatch.setattr(management, "get_all_route_mappings", _mappings)
    served = Starlette(routes=[Route("/api/probe-catalogued", _h, methods=["GET"])])
    commit_generation(route_registry, ProbeRoute("/api/probe-catalogued", tags=("probe-served",)))
    stage_generation(route_registry, ProbeRoute("/api/probe-catalogued", tags=("probe-building",)))
    serve(served)
    try:
        data = response_data(await api_keys.list_routes(_req()))
    finally:
        route_registry.abort_staging()
    assert [entry["tags"] for entry in data] == [["probe-served"]]


async def test_list_routes_catalogs_the_app_the_process_serves(
    monkeypatch: pytest.MonkeyPatch, serve: Callable[[object], None]
) -> None:
    # The serving surface the live generation records is the route-bearing Starlette app.
    #
    # Boot the process app under a full default manifest and probe INSIDE the context: the
    # route table hangs off the live epoch's serving core, which each ``app_context`` builds
    # fresh from that manifest's effective router set. A sibling test that last booted the
    # singleton under a curated ``default_routers="none"`` manifest leaves only the core
    # tier on the serving core, so reading the ambient singleton would see a route table
    # missing the default routers; a fresh default boot here makes the surface deterministic.
    from starlette.routing import Mount

    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    async def _mappings() -> dict[str, str]:
        return {}

    monkeypatch.setattr(management, "get_all_route_mappings", _mappings)
    async with app.app_context(Manifest.model_validate({})):
        star = app.http_app()
        routing_app = getattr(star, "mcp_lifespan_app", star)
        paths = {getattr(route, "path", None) for route in routing_app.routes}
        assert {"/api/auth/routes", "/api/auth/public-routes", "/api/hooks/verifiers"} <= paths
        assert any(isinstance(route, Mount) for route in routing_app.routes)

        # The catalog IS that app's live table: the custom routes present, the sub-MCP Mount excluded.
        serve(routing_app)
        catalog = response_data(await api_keys.list_routes(_req()))
        catalog_paths = {entry["path"] for entry in catalog}
        assert {"/api/auth/routes", "/api/auth/public-routes", "/api/hooks/verifiers"} <= catalog_paths
        assert "/app" not in catalog_paths
        # The transport route the same build MOUNTED is in the table, so it is catalogued —
        # but it joins no metadata: no grant can open a mount, so the Roles page must not be
        # offered tags or an action-class for it.
        transport = next(entry for entry in catalog if entry["path"] == "/mcp")
        assert (transport["tags"], transport["summary"], transport["action"]) == ([], "", None)


async def test_list_routes_marks_the_routes_public_by_their_declaration(
    monkeypatch: pytest.MonkeyPatch, serve: Callable[[object], None]
) -> None:
    # A route declared public answers everyone whatever scope a row maps it to, so the
    # catalogue says so: ``declared_public`` is the same declaration the access check reads.
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    async def _mappings() -> dict[str, str]:
        return {}

    monkeypatch.setattr(management, "get_all_route_mappings", _mappings)
    async with app.app_context(Manifest.model_validate({})):
        star = app.http_app()
        routing_app = getattr(star, "mcp_lifespan_app", star)
        serve(routing_app)
        catalog = response_data(await api_keys.list_routes(_req()))
    by_path = {entry["path"]: entry for entry in catalog}
    assert by_path["/health"]["declared_public"] is True
    assert by_path["/api/auth/routes"]["declared_public"] is False


async def test_list_routes_reports_each_routes_role_reach(
    monkeypatch: pytest.MonkeyPatch, serve: Callable[[object], None]
) -> None:
    # Each row carries the server's decision of what opens the route for a non-admin role.
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    async def _mappings() -> dict[str, str]:
        return {}

    monkeypatch.setattr(management, "get_all_route_mappings", _mappings)
    async with app.app_context(Manifest.model_validate({})):
        star = app.http_app()
        routing_app = getattr(star, "mcp_lifespan_app", star)
        serve(routing_app)
        catalog = response_data(await api_keys.list_routes(_req()))
    by_key = {(entry["path"], tuple(entry["methods"])): entry for entry in catalog}
    assert by_key[("/api/auth/api-keys", ("POST",))]["role_reach"] == "self_service"
    assert by_key[("/api/auth/scopes", ("POST",))]["role_reach"] == "admin_only"
    assert by_key[("/api/tools", ("GET",))]["role_reach"] == "level"
    assert by_key[("/ready", ("GET",))]["role_reach"] == "public"


async def test_add_scope_url_refuses_a_route_public_by_its_declaration(store: _Fakes) -> None:
    # Mapping a declared-public route into a scope would read as protecting it while it
    # stays open to everyone, so the write door refuses it and writes nothing.
    resp = await api_keys.add_scope_url(_req(body={"scope_id": "studio", "url": "/health"}))
    assert resp.status_code == 400
    assert response_error(resp) == (
        "'/health' is public by its own declaration and stays open to everyone whatever scope it is "
        "mapped to, so it cannot be mapped into scope 'studio'"
    )
    assert store.pg.route("/health") is None


# -- public route pins (/api/auth/public-routes) -----------------------------


async def test_public_route_pin_lifecycle(store: _Fakes) -> None:
    # POST pins a url public.
    resp = await api_keys.pin_public_route(_req(body={"url": "/open"}))
    assert resp.status_code == 200
    assert response_data(resp) == {"url": "/open", "emptied_scope": None, "rewritten_keys": 0}
    # GET lists it, and it is a marker-valued route row — not a scope.
    assert response_data(await api_keys.list_public_routes(_req())) == ["/open"]
    assert store.pg.route("/open")["scope_id"] == S.public_resource_id
    assert (await management.get_all_existing_scopes()) == {}
    # DELETE unpins it.
    resp = await api_keys.unpin_public_route(_req(body={"url": "/open"}))
    assert resp.status_code == 200
    assert response_data(resp) == {"url": "/open"}
    assert response_data(await api_keys.list_public_routes(_req())) == []


async def test_pin_public_route_with_pattern_registers_it(store: _Fakes) -> None:
    resp = await api_keys.pin_public_route(_req(body={"url": "/events/{id}", "pattern": r"/events/\d+"}))
    assert resp.status_code == 200
    assert await management.get_all_existing_patterns() == {"/events/{id}": r"/events/\d+"}


async def test_a_url_moved_with_keep_pattern_keeps_the_pattern_it_holds(store: _Fakes) -> None:
    url, pattern = "/events/{id}", r"^/events/\d+$"
    resp = await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": url, "pattern": pattern}))
    assert resp.status_code == 200

    resp = await api_keys.add_scope_url(_req(body={"scope_id": "scope-b", "url": url, "keep_pattern": True}))
    assert resp.status_code == 200
    assert await management.get_all_existing_patterns() == {url: pattern}
    assert await management.get_all_existing_scopes() == {url: "scope-b"}

    resp = await api_keys.pin_public_route(_req(body={"url": url, "keep_pattern": True}))
    assert resp.status_code == 200
    assert await management.get_all_existing_patterns() == {url: pattern}
    assert await management.get_public_route_pins() == [url]


@pytest.mark.parametrize(
    ("words", "refusal"),
    [
        ({"pattern": "/x/.*", "keep_pattern": True}, "pattern and keep_pattern cannot both be given"),
        ({"keep_pattern": "yes"}, "keep_pattern must be a boolean"),
    ],
)
async def test_a_route_write_refuses_a_keep_pattern_it_cannot_follow(
    store: _Fakes, words: dict[str, object], refusal: str
) -> None:
    for resp in (
        await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/x", **words})),
        await api_keys.pin_public_route(_req(body={"url": "/x", **words})),
    ):
        assert resp.status_code == 400
        assert response_error(resp) == refusal
    assert store.pg.routes == []


async def test_unpin_unpinned_route_is_404(store: _Fakes) -> None:
    resp = await api_keys.unpin_public_route(_req(body={"url": "/never"}))
    assert resp.status_code == 404
    # The offending url is echoed back verbatim, not just a generic message.
    assert response_error(resp) == "url is not pinned public: '/never'"


async def test_pin_public_route_rejects_reserved_management_prefix(store: _Fakes) -> None:
    # The pin door must not be usable to de-authenticate the control plane: a url under
    # a reserved management prefix is a loud 400 and writes nothing (no version bump).
    resp = await api_keys.pin_public_route(_req(body={"url": "/api/auth/api-keys"}))
    assert resp.status_code == 400
    assert "reserved" in response_error(resp)
    assert store.pg.routes == []
    assert S.policy_version_key not in store.redis._strings


async def test_add_scope_url_rejects_public_marker(store: _Fakes) -> None:
    resp = await api_keys.add_scope_url(_req(body={"scope_id": S.public_resource_id, "url": "/x"}))
    assert resp.status_code == 400
    assert "public marker" in response_error(resp)
    # Nothing written to the scope machinery.
    assert store.pg.routes == []


async def test_add_scope_url_rejects_the_universal_scope(store: _Fakes) -> None:
    resp = await api_keys.add_scope_url(_req(body={"scope_id": "*", "url": "/x"}))
    assert resp.status_code == 400
    assert "universal grant" in response_error(resp)
    assert store.pg.routes == []


async def test_pin_and_unpin_bump_policy_version(store: _Fakes) -> None:
    v0 = int(store.redis._strings.get(S.policy_version_key, 0))
    await api_keys.pin_public_route(_req(body={"url": "/open"}))
    v1 = int(store.redis._strings[S.policy_version_key])
    assert v1 > v0
    await api_keys.unpin_public_route(_req(body={"url": "/open"}))
    v2 = int(store.redis._strings[S.policy_version_key])
    assert v2 > v1


async def test_unpin_404_does_not_bump_version(store: _Fakes) -> None:
    # A failed unpin wrote nothing, so it must not bump the version.
    assert S.policy_version_key not in store.redis._strings
    resp = await api_keys.unpin_public_route(_req(body={"url": "/never"}))
    assert resp.status_code == 404
    assert S.policy_version_key not in store.redis._strings


async def test_pin_public_route_missing_url_400(store: _Fakes) -> None:
    resp = await api_keys.pin_public_route(_req(body={}))
    assert resp.status_code == 400
    assert "url" in response_error(resp)


async def test_unpin_public_route_missing_url_400(store: _Fakes) -> None:
    resp = await api_keys.unpin_public_route(_req(body={}))
    assert resp.status_code == 400
    assert "url" in response_error(resp)


# -- GET /api/auth/me (the capability projection route) ----------------------


def _authed_me_request(user_id: str, scopes: list[str], claims: dict) -> Request:
    """A Request carrying an authenticated ``TaiUser`` in scope, as the guard stack
    binds it — the ``/me`` extractor reads ``request.user`` / ``request.auth``."""
    from fastmcp.server.auth import AccessToken
    from starlette.authentication import AuthCredentials
    from starlette.requests import Request as StarletteRequest

    from tai42_skeleton.access_control.user import TaiUser

    user = TaiUser(AccessToken(token="t", client_id=user_id, scopes=list(scopes), claims=claims))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/auth/me",
        "headers": [],
        "query_string": b"",
        "user": user,
        "auth": AuthCredentials(list(scopes)),
    }
    return StarletteRequest(scope)


async def test_get_me_gate_off_returns_synthetic_total(store: _Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    # With the gate OFF the route answers the deployment principal's TOTAL projection:
    # admin, ["*"], the ``deployment`` identity, and empty list fields.
    from tai42_skeleton.access_control.settings import AccessControlSettings

    disabled = AccessControlSettings(enable=False, auth_providers=["redis"])
    monkeypatch.setattr(api_keys, "access_control_settings", lambda: disabled)
    resp = await api_keys.get_me(_req())
    assert resp.status_code == 200
    data = response_data(resp)
    assert data["user_id"] == "deployment"
    assert data["admin"] is True
    assert data["scopes"] == ["*"]
    assert data["routes"] == []
    assert data["route_patterns"] == []
    assert data["sub_mcp"] == []
    assert data["tools"] == []
    # ``mintable`` is DERIVED from the provider chain (redis mints), never hardcoded.
    assert data["mintable"] is True
    assert data["access_control_enabled"] is False


async def test_get_me_gate_on_wraps_projection(store: _Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    # Gate ON: the extractor derives the caller's identity/scopes/claims from the authed
    # request and the operation wraps ``build_projection`` in the ``{"data": ...}``
    # envelope. The projection itself is exercised in tests/access_control/test_projection.
    from tai42_skeleton.access_control.projection import ProjectionResult

    captured: dict = {}

    async def fake_build(user_id: str, effective_scopes: list[str], claims: dict) -> ProjectionResult:
        captured["args"] = (user_id, list(effective_scopes), dict(claims))
        return ProjectionResult(
            user_id=user_id,
            owner_user_id=None,
            principal=None,
            admin=False,
            public_resource_id="public",
            scopes=list(effective_scopes),
            routes=[],
            route_patterns=[],
            sub_mcp=[],
            tools=[],
            mintable=True,
            access_control_enabled=True,
        )

    monkeypatch.setattr(me, "build_projection", fake_build)
    resp = await api_keys.get_me(_authed_me_request("u1", ["read"], {"sub": "u1"}))
    assert resp.status_code == 200
    data = response_data(resp)
    assert data["user_id"] == "u1"
    assert data["scopes"] == ["read"]
    assert data["access_control_enabled"] is True
    # The edge passed the effective scopes + claims through verbatim (scopes are READ).
    assert captured["args"] == ("u1", ["read"], {"sub": "u1"})


# -- the stored template id a condition names ---------------------------------

_ACL_LINE = "stored id 'jq/acl' at condition is not a stored template"


@pytest.fixture
def acl_store(monkeypatch: pytest.MonkeyPatch) -> InMemoryTextStorage:
    storage = InMemoryTextStorage({})
    install_held_stored_files(monkeypatch, storage)
    return storage


async def test_create_naming_a_condition_id_the_store_lacks_is_400(
    store: _Fakes, acl_store: InMemoryTextStorage
) -> None:
    resp = await api_keys.create_api_key(
        _req(body={"user_id": "u1", "description": "d", "scopes": [], "condition": {"id": "jq/acl"}})
    )
    assert resp.status_code == 400
    assert response_error(resp) == _ACL_LINE
    assert store.pg.policy("u1") is None


async def test_edit_naming_a_condition_id_the_store_lacks_is_400(store: _Fakes, acl_store: InMemoryTextStorage) -> None:
    await _seed_key(store, condition="a")
    resp = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": {"id": "jq/acl"}}))
    assert resp.status_code == 400
    assert response_error(resp) == _ACL_LINE
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("a")


async def test_rollback_to_a_version_naming_an_id_the_store_lacks_is_400(
    store: _Fakes, pg_store: MemoryVersionedStore, acl_store: InMemoryTextStorage
) -> None:
    acl_store.items["jq/acl"] = ".ok"
    await api_keys.add_scope_url(_req(body={"scope_id": "scope-a", "url": "/a"}))
    await api_keys.create_api_key(
        _req(body={"user_id": "u1", "description": "d", "scopes": ["scope-a"], "condition": {"id": "jq/acl"}})
    )
    await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": _cond("b")}))  # v2 active
    del acl_store.items["jq/acl"]

    resp = await api_keys.rollback_policy(_req(path_params={"user_id": "u1"}, body={"version": 1}))
    assert resp.status_code == 400
    assert response_error(resp) == _ACL_LINE
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("b")
    assert pg_store.docs[("ac_policy", "u1")]["active"] == 2


# -- a condition that renders empty -------------------------------------------

_RENDERS_EMPTY = (
    "condition renders empty, which denies at enforcement and would lock the key out; "
    "author a condition that renders to a non-empty jq expression"
)
_EMPTY_CONDITIONS = pytest.mark.parametrize(
    "condition",
    [{"content": ""}, {"content": "{% if tier %}.ok{% endif %}", "kwargs": {"tier": ""}}, {"id": "blank"}],
    ids=["inline", "inline-template", "stored"],
)


@_EMPTY_CONDITIONS
async def test_create_with_a_condition_that_renders_empty_is_400_and_writes_nothing(
    store: _Fakes, acl_store: InMemoryTextStorage, condition: dict[str, Any]
) -> None:
    acl_store.items["blank"] = ""
    resp = await api_keys.create_api_key(
        _req(body={"user_id": "u1", "description": "d", "scopes": ["*"], "condition": condition})
    )
    assert resp.status_code == 400
    assert response_error(resp) == _RENDERS_EMPTY
    assert store.pg.policy("u1") is None
    assert await management.api_key_state("u1") == "absent"


@_EMPTY_CONDITIONS
@pytest.mark.parametrize("user_id", ["u1", "alice"], ids=["key", "principal"])
async def test_edit_to_a_condition_that_renders_empty_is_400_and_writes_nothing(
    store: _Fakes, acl_store: InMemoryTextStorage, condition: dict[str, Any], user_id: str
) -> None:
    acl_store.items["blank"] = ""
    await _seed_key(store, condition="a")
    store.pg.add_principal("alice")
    store.pg.add_policy("alice", scopes=["*"], condition=_cond_doc("a"))
    before = store.pg.policy_body(user_id)
    resp = await api_keys.edit_api_key(_req(path_params={"user_id": user_id}, body={"condition": condition}))
    assert resp.status_code == 400
    assert response_error(resp) == _RENDERS_EMPTY
    assert store.pg.policy_body(user_id) == before


async def test_a_condition_that_does_not_render_is_400_at_create_and_edit(
    store: _Fakes, acl_store: InMemoryTextStorage
) -> None:
    await _seed_key(store, condition="a")
    broken = _cond("{{ 1 / 0 }}")
    created = await api_keys.create_api_key(
        _req(body={"user_id": "u2", "description": "d", "scopes": ["*"], "condition": broken})
    )
    edited = await api_keys.edit_api_key(_req(path_params={"user_id": "u1"}, body={"condition": broken}))
    for resp in (created, edited):
        assert resp.status_code == 400
        assert "division by zero" in response_error(resp)
    assert store.pg.policy("u2") is None
    assert store.pg.policy_body("u1")["condition"] == _cond_doc("a")
