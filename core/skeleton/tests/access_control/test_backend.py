"""Behavior of ``AccessControlAuthBackend``: credential extraction order, the
unauthenticated / invalid / valid token outcomes, the authenticate step that fetches the
standing + context, and the policy decision that renders the condition and enforces it.
"""

from __future__ import annotations

import contextlib

import pytest
from fastmcp.server.auth import AccessToken
from starlette.authentication import AuthenticationError
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.access_control import policy as policy_module
from tai42_skeleton.access_control.backend import AuthorizationError, CredentialCheckUnavailableError
from tai42_skeleton.access_control.role_surface import EDITOR_JQ, VIEWER_JQ
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.user import TaiUser, effective_scopes

from .._fakes.jq_owner_views import serve_broken_library, serve_owner_views
from ._auth_backend import TokenTableVerifier, auth_backend, authenticate_and_decide, http_connection
from .conftest import FakeRedis

# The enforcer reads the policy body from the Postgres store; no test opens a real one.
pytestmark = pytest.mark.usefixtures("pg")


class _OwnedKeyVerifier:
    """Returns a fixed identity carrying an owner claim (an owned key)."""

    def __init__(self, user_id: str, owner: str) -> None:
        self._user_id = user_id
        self._owner = owner

    async def verify_token(self, token: str) -> AccessToken | None:
        return AccessToken(
            token=token,
            client_id=self._user_id,
            scopes=[],
            claims={"sub": self._user_id, OWNER_USER_ID_CLAIM: self._owner},
        )


class _SpyVerifier:
    """Records whether verify_token was called (for the public short-circuit pin)."""

    def __init__(self) -> None:
        self.called = 0

    async def verify_token(self, token: str) -> AccessToken | None:
        self.called += 1
        return AccessToken(token=token, client_id="u", scopes=[], claims={})


async def test_no_credentials_is_unauthenticated():
    backend = auth_backend(TokenTableVerifier({}))
    assert await backend.authenticate(http_connection()) is None


async def test_invalid_credentials_raise():
    backend = auth_backend(TokenTableVerifier({}))
    with pytest.raises(AuthenticationError, match="Invalid API key"):
        await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer nope"}))


async def test_bearer_token_is_split_from_scheme(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("u1", scopes=["res-a"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"good": "u1"}), settings)
    _creds, user = await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer good"}))
    assert isinstance(user, TaiUser)
    assert user.token.client_id == "u1"


async def test_authorization_without_space_is_used_whole(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("u2", scopes=["res-a"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"rawtoken": "u2"}), settings)
    _creds, user = await authenticate_and_decide(backend, http_connection({"Authorization": "rawtoken"}))
    assert isinstance(user, TaiUser)
    assert user.token.client_id == "u2"


async def test_basic_scheme_is_never_a_bearer_candidate():
    # The verifier would accept "zzz" — but a Basic credential must never be
    # tried as a bearer token, so no candidate exists and the caller stays
    # unauthenticated.
    backend = auth_backend(TokenTableVerifier({"zzz": "u9"}))
    assert await backend.authenticate(http_connection({"Authorization": "Basic zzz"})) is None


async def test_bearer_token_with_extra_space_is_stripped(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("u5", scopes=["res-a"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"tok": "u5"}), settings)
    # A double space after the scheme leaves a leading space on the token; the
    # stripped value is what gets verified.
    _creds, user = await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer  tok"}))
    assert isinstance(user, TaiUser)
    assert user.token.client_id == "u5"


async def test_x_api_key_header_is_used(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("u3", scopes=["res-a"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"key123": "u3"}), settings)
    _creds, user = await authenticate_and_decide(backend, http_connection({"X-Api-Key": "key123"}))
    assert isinstance(user, TaiUser)
    assert user.token.client_id == "u3"


async def test_authorization_header_wins_over_x_api_key(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("auth-user", scopes=["res-a"])
    pg.add_policy("api-user", scopes=["res-a"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    # Both credentials are independently valid but map to different users.
    backend = auth_backend(TokenTableVerifier({"auth-tok": "auth-user", "api-tok": "api-user"}), settings)
    _creds, user = await authenticate_and_decide(
        backend, http_connection({"Authorization": "Bearer auth-tok", "X-Api-Key": "api-tok"})
    )
    assert isinstance(user, TaiUser)
    # Authorization is candidate #1, so its identity wins over the also-valid
    # X-Api-Key — the priority order, not just presence, is what's asserted.
    assert user.token.client_id == "auth-user"


async def test_verifier_error_falls_through_to_next_candidate(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("u4", scopes=["res-a"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    verifier = TokenTableVerifier({"good-key": "u4"}, raise_for={"boom-bearer"})
    backend = auth_backend(verifier, settings)
    # Authorization raises in the verifier; X-Api-Key is the valid fallback.
    _creds, user = await authenticate_and_decide(
        backend, http_connection({"Authorization": "Bearer boom-bearer", "X-Api-Key": "good-key"})
    )
    assert isinstance(user, TaiUser)
    assert user.token.client_id == "u4"


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer boom"},
        {"Authorization": "Bearer boom", "X-Api-Key": "bad"},
        {"Authorization": "Bearer bad", "X-Api-Key": "boom"},
    ],
    ids=["alone", "before-an-invalid-key", "after-an-invalid-key"],
)
async def test_a_provider_failure_on_a_credential_is_not_an_invalid_key(headers):
    backend = auth_backend(TokenTableVerifier({}, raise_for={"boom"}))
    with pytest.raises(CredentialCheckUnavailableError) as excinfo:
        await backend.authenticate(http_connection(headers))
    # It stays an authentication error, so access stays closed.
    assert isinstance(excinfo.value, AuthenticationError)


async def test_a_rejected_key_is_an_invalid_key_and_no_provider_failure():
    backend = auth_backend(TokenTableVerifier({}, raise_for={"boom"}))
    with pytest.raises(AuthenticationError, match="Invalid API key") as excinfo:
        await backend.authenticate(http_connection({"Authorization": "Bearer bad"}))
    assert not isinstance(excinfo.value, CredentialCheckUnavailableError)


async def test_authenticate_attaches_policy_scopes_when_condition_passes(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("u1", scopes=["res-a", "res-b"], condition={"content": '.sub == "u1"'})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"good": "u1"}), settings)
    creds, user = await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer good"}))
    assert isinstance(user, TaiUser)
    assert creds.scopes == ["res-a", "res-b"]
    assert user.token.scopes == ["res-a", "res-b"]
    # The condition was rendered through the bound template manager.
    assert bound_app.storage.resource_manager.rendered


async def test_credential_for_a_principal_with_no_policy_is_denied(monkeypatch, bound_app):
    # A revoke deletes the policy row before the identity record, so a fault in between
    # leaves a credential that still verifies against a principal with no policy.
    settings = AccessControlSettings()
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"ghost": "revoked-user"}), settings)
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer ghost"}))


async def test_authenticate_fails_closed_when_live_context_unavailable(monkeypatch, caplog, pg):
    """A live-context outage must deny, not authenticate against empty data. The
    fetch error is wrapped into a clean ``AuthorizationError`` (a fail-closed deny
    the AuthenticationMiddleware renders as 403) rather than leaking out as a raw
    500 or being masked as an empty, possibly-permissive context.

    The client-facing message stays generic — the underlying "redis down" detail
    must never reach the caller — while the full detail is logged server-side.
    """
    settings = AccessControlSettings()
    pg.add_policy("u1", scopes=["res-a"])
    fake = FakeRedis(raise_hgetall=RuntimeError("redis down"))
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(fake))
    backend = auth_backend(TokenTableVerifier({"good": "u1"}), settings)
    with caplog.at_level("ERROR"), pytest.raises(AuthorizationError) as excinfo:
        await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer good"}))
    # Client-facing message is generic and discloses no internal detail.
    assert str(excinfo.value) == "Access Denied"
    assert "redis down" not in str(excinfo.value)
    # The underlying detail is retained server-side for operators.
    assert "redis down" in caplog.text


async def test_authenticate_allows_when_no_condition_configured(monkeypatch, bound_app, pg):
    # A policy with scopes but NO condition is enforced as a no-op allow: the caller is
    # authenticated with its scopes.
    settings = AccessControlSettings()
    pg.add_policy("u1", scopes=["res-a", "res-b"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"good": "u1"}), settings)
    creds, user = await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer good"}))
    assert isinstance(user, TaiUser)
    assert creds.scopes == ["res-a", "res-b"]


async def test_authenticate_denies_when_configured_condition_renders_empty(monkeypatch, bound_app, caplog, pg):
    # A condition WAS configured (via a stored id) but renders to empty. This must
    # fail closed as a deny, never be treated as "no condition" (which would let
    # the caller through against a condition that never passed).
    settings = AccessControlSettings()
    pg.add_policy("u1", scopes=["res-a"], condition={"id": "renders-to-nothing"})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"good": "u1"}), settings)
    with caplog.at_level("ERROR"), pytest.raises(AuthorizationError) as excinfo:
        await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer good"}))
    # The caller only ever sees the generic message.
    assert str(excinfo.value) == "Access Denied"
    # The enforcement failure is logged server-side.
    assert "policy enforcement failed" in caplog.text


async def test_authenticate_denies_when_condition_fails(monkeypatch, bound_app, caplog, pg):
    settings = AccessControlSettings()
    pg.add_policy("u1", scopes=["res-a"], condition={"content": '.sub == "someone-else"'})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"good": "u1"}), settings)
    with caplog.at_level("ERROR"), pytest.raises(AuthorizationError) as excinfo:
        await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer good"}))
    # A policy denial surfaces only the generic message to the caller.
    assert str(excinfo.value) == "Access Denied"
    # The enforcement failure is logged server-side.
    assert "policy enforcement failed" in caplog.text


# -- effective-scopes helper (owned-key attenuation) -------------------------


def test_effective_scopes_intersection():
    assert effective_scopes(["a", "b", "c"], ["b", "c", "d"]) == ["b", "c"]


def test_effective_scopes_disjoint_is_empty():
    assert effective_scopes(["a"], ["b"]) == []


def test_effective_scopes_star_owner_caps_nothing():
    assert effective_scopes(["a", "b"], ["*"]) == ["a", "b"]


def test_effective_scopes_star_key_collapses_to_owner():
    assert effective_scopes(["*"], ["a", "b"]) == ["a", "b"]


# -- owned-key attenuation (full authenticate flow) --------------------------


async def test_owned_key_scopes_intersect_owner(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["a", "b"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    pg.add_policy("owner1", scopes=["b", "c"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    creds, user = await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}))
    assert isinstance(user, TaiUser)
    assert creds.scopes == ["b"]  # ["a","b"] ∩ ["b","c"]


async def test_owned_key_star_collapses_to_owner_scopes(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    pg.add_policy("owner1", scopes=["read"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    creds, _user = await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}))
    assert creds.scopes == ["read"]


async def test_owned_key_denied_when_owner_disabled(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    pg.add_policy("owner1", scopes=["a"], policy_data={"disabled": True})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}))


async def test_owned_key_denied_when_owner_policy_empty(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    # No owner policy row → empty AccessPolicy() default → deny.
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}))


async def test_direct_disabled_principal_denied(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("u1", scopes=["a"], policy_data={"disabled": True})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"good": "u1"}), settings)
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer good"}))


async def test_owned_key_owner_condition_denies_while_key_passes(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})  # no key condition
    pg.add_policy("owner1", scopes=["a"], condition={"content": '.request.path == "/never"'})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}, path="/x"))


@pytest.mark.parametrize(
    ("key_used", "owner_used", "admitted"),
    [("0", "5", False), ("5", "0", True), ("0", "not-json", False)],
    ids=["owner-over-the-limit", "key-over-the-limit", "owner-usage-unreadable"],
)
async def test_the_owner_condition_reads_the_owners_own_usage(
    monkeypatch, bound_app, pg, key_used, owner_used, admitted
):
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})  # no key condition
    pg.add_policy(
        "owner1", scopes=["a"], policy_data={"limit": 5}, condition={"content": ".context.used < .policy.limit"}
    )
    usage = {
        f"{settings.context_prefix}key1": {"used": key_used},
        f"{settings.context_prefix}owner1": {"used": owner_used},
    }
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis(hashes=usage)))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    with contextlib.nullcontext() if admitted else pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}, path="/x"))


async def test_owned_key_both_conditions_pass_allows(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy(
        "key1",
        scopes=["a"],
        policy_data={OWNER_USER_ID_CLAIM: "owner1"},
        condition={"content": '.request.path == "/x"'},
    )
    pg.add_policy("owner1", scopes=["a"], condition={"content": '.request.path == "/x"'})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    creds, user = await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}, path="/x"))
    assert isinstance(user, TaiUser)
    assert creds.scopes == ["a"]


async def test_a_key_and_its_owner_compose_in_the_owners_view_bound_once_per_request(monkeypatch, bound_app, pg):
    asked = serve_owner_views(owner1="def mine: true;", key1="def mine: false;")
    pg.add_policy("key1", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "owner1"}, condition={"content": "mine"})
    pg.add_policy("owner1", scopes=["a"], condition={"content": "mine"})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), AccessControlSettings())
    creds, _user = await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}, path="/x"))
    assert creds.scopes == ["a"]
    assert asked == ["owner1"]


async def test_a_def_outside_the_holders_view_denies(monkeypatch, bound_app, caplog, pg):
    serve_owner_views(someone="def theirs: true;")
    pg.add_policy("u1", scopes=["a"], condition={"content": "theirs"})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"good": "u1"}), AccessControlSettings())
    with caplog.at_level("ERROR"), pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer good"}))
    assert "theirs/0 is not defined" in caplog.text


async def test_a_library_that_does_not_build_denies_a_conditioned_principal_alone(monkeypatch, bound_app, pg):
    serve_broken_library()
    pg.add_policy("plain", scopes=["a"])
    pg.add_policy("fenced", scopes=["a"], condition={"content": "true"})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"p": "plain", "f": "fenced"}), AccessControlSettings())
    creds, _user = await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer p"}))
    assert creds.scopes == ["a"]
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer f"}))


async def test_owned_key_owner_editor_role_reaches_me(monkeypatch, bound_app, pg):
    # An owned key whose OWNER carries the seeded EDITOR_JQ passes GET /api/auth/me: the
    # owner-condition second pass admits the capability-projection route by its self-service declaration,
    # so a scoped delegated key can still introspect its own capabilities.
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})  # no key condition
    pg.add_policy("owner1", scopes=["*"], condition={"content": EDITOR_JQ})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    _creds, user = await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}, path="/api/auth/me"))
    assert isinstance(user, TaiUser)


async def test_owned_key_owner_editor_role_denied_on_admin_area(monkeypatch, bound_app, pg):
    # The mirror: the same owner EDITOR_JQ still fences the access-control admin area, so
    # the owned key is denied a non-carved /api/auth route (the owner second pass denies).
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    pg.add_policy("owner1", scopes=["*"], condition={"content": EDITOR_JQ})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}, path="/api/auth/public-routes"))


async def test_editor_key_denied_on_public_routes_baseline(monkeypatch, bound_app, pg):
    # Baseline (no mount prefix): the editor ceiling fences the access-control admin area,
    # so an editor key is denied POST /api/auth/public-routes (it cannot pin routes public).
    settings = AccessControlSettings()
    pg.add_policy("ed", scopes=["*"], condition={"content": EDITOR_JQ})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"tok": "ed"}), settings)
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(
            backend, http_connection({"Authorization": "Bearer tok"}, path="/api/auth/public-routes", method="POST")
        )


async def test_editor_key_denied_on_public_routes_under_root_path(monkeypatch, bound_app, pg):
    # Under a mount prefix (root_path="/mnt") the request still routes to
    # ``/api/auth/public-routes``, but the jq auth context's ``request.path`` must be the
    # ROOT-STRIPPED path — otherwise the ceiling's ``/api/auth`` fence misses
    # ``/mnt/api/auth/public-routes``, admits the editor, and the pin route (which carries no
    # admin check of its own) lets an editor key pin routes public.
    settings = AccessControlSettings()
    pg.add_policy("ed", scopes=["*"], condition={"content": EDITOR_JQ})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"tok": "ed"}), settings)
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(
            backend,
            http_connection(
                {"Authorization": "Bearer tok"},
                path="/mnt/api/auth/public-routes",
                method="POST",
                root_path="/mnt",
            ),
        )


async def test_role_read_fence_holds_under_root_path(monkeypatch, bound_app, pg):
    # Same root cause on the READ fence: under a mount prefix a GET to an access-control
    # admin route the role does not carve in (here ``/api/auth/public-routes``) must stay
    # denied — the editor and viewer ceilings both gate reads of ``/api/auth`` via the
    # root-stripped path. (The viewer's write-carve already blocks writes regardless; this
    # guards the read side both roles share.)
    settings = AccessControlSettings()
    for role, jq in (("ed", EDITOR_JQ), ("vw", VIEWER_JQ)):
        pg.add_policy(role, scopes=["*"], condition={"content": jq})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    for role in ("ed", "vw"):
        backend = auth_backend(TokenTableVerifier({"tok": role}), settings)
        with pytest.raises(AuthorizationError):
            await authenticate_and_decide(
                backend,
                http_connection(
                    {"Authorization": "Bearer tok"},
                    path="/mnt/api/auth/public-routes",
                    method="GET",
                    root_path="/mnt",
                ),
            )


async def test_owner_condition_sees_owner_scopes_not_attenuated(monkeypatch, bound_app, pg):
    # The owner condition references ``.scopes`` and gates on the OWNER's scope count (5).
    # The key's scopes attenuate to key∩owner (3), so the condition passes ONLY if the
    # owner-condition pass is judged against the OWNER's scopes, not the attenuated set.
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["a", "b", "c"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})  # no key condition
    pg.add_policy("owner1", scopes=["a", "b", "c", "d", "e"], condition={"content": "(.scopes | length) == 5"})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    creds, user = await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}))
    assert isinstance(user, TaiUser)
    # The finalized scopes stay the attenuated key∩owner set.
    assert creds.scopes == ["a", "b", "c"]


async def test_owner_condition_denies_when_gated_on_attenuated_length(monkeypatch, bound_app, pg):
    # The mirror image: the owner condition gates on the ATTENUATED length (3). Because the
    # owner-condition pass now sees the OWNER's 5 scopes, it evaluates false and DENIES —
    # proving the pass is not judged against the attenuated set (which would have passed).
    settings = AccessControlSettings()
    pg.add_policy("key1", scopes=["a", "b", "c"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    pg.add_policy("owner1", scopes=["a", "b", "c", "d", "e"], condition={"content": "(.scopes | length) == 3"})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(_OwnedKeyVerifier("key1", "owner1"), settings)
    with pytest.raises(AuthorizationError):
        await authenticate_and_decide(backend, http_connection({"X-Api-Key": "k"}))


async def test_pre_auth_route_short_circuits_without_verifying(monkeypatch):
    settings = AccessControlSettings()
    spy = _SpyVerifier()
    backend = auth_backend(spy, settings)
    # A garbage credential on a route declaring ``pre_auth=True`` (the login methods door)
    # yields the unauthenticated result with the verifier NEVER called.
    assert (
        await backend.authenticate(http_connection({"Authorization": "Bearer garbage"}, path="/api/login/methods"))
        is None
    )
    assert spy.called == 0


async def test_operator_prefix_short_circuits_without_verifying(monkeypatch):
    # An operator's own always-public prefix feeds the same skip as a route's declaration.
    settings = AccessControlSettings(always_public_path_prefixes=("/portal",))
    spy = _SpyVerifier()
    backend = auth_backend(spy, settings)
    assert await backend.authenticate(http_connection({"Authorization": "Bearer garbage"}, path="/portal/form")) is None
    assert spy.called == 0


async def test_a_served_method_decides_the_pre_auth_skip():
    # The declaration is per served method: ``POST /api/login/methods`` is no declared route,
    # so a presented credential there is verified.
    spy = _SpyVerifier()
    backend = auth_backend(spy, AccessControlSettings())
    assert backend._is_pre_auth_surface("/api/login/methods", "GET") is True
    assert backend._is_pre_auth_surface("/api/login/methods", "POST") is False
    assert backend._is_pre_auth_surface("/api/login/methods", None) is False


@pytest.mark.parametrize("path", ["/api/login/methods", "/%61pi/login/methods", "/api/login/methods/"])
async def test_step0_decides_the_pre_auth_surface_on_the_canonical_form(path):
    """Step 0 and the resource guard read ONE route declaration over ONE canonical form, so a
    login path spelled another way cannot be public to the guard yet credential-verified here."""
    settings = AccessControlSettings()
    spy = _SpyVerifier()
    backend = auth_backend(spy, settings)

    assert await backend.authenticate(http_connection({"Authorization": "Bearer garbage"}, path=path)) is None
    assert spy.called == 0


@pytest.mark.parametrize(
    "path",
    [
        "/api/login/../auth/api-keys",
        "/api//login/methods",
        "/api/login/./methods",
        "/api/login/methods/.",
        "/api/tools/../login/methods",
        "/api/login",
        "/api/login%2Fmethods",
        "/api/login\\x",
        "/portal/../api/auth/api-keys",
        "/portalx/form",
        "/portal\\x",
    ],
)
async def test_step0_never_admits_a_path_that_only_looks_like_the_pre_auth_surface(path):
    """A traversal out of or into a declared login route or an operator prefix, a path no route
    declares, a neighbour the segment-aware prefix match must not swallow, and a path with no
    canonical form: none may skip credential verification.

    ``authenticate`` canonicalizes the raw target FIRST (malformed → ``None``)
    then asks ``_is_pre_auth_surface`` of that form — the same two steps composed here."""
    from tai42_skeleton.access_control.path_canon import MalformedPathError, request_routed_path

    settings = AccessControlSettings(always_public_path_prefixes=("/portal",))
    backend = auth_backend(_SpyVerifier(), settings)
    try:
        routed = request_routed_path({"raw_path": path.encode("ascii"), "path": path})
    except MalformedPathError:
        routed = None
    assert backend._is_pre_auth_surface(routed, "GET") is False


async def test_same_credential_on_protected_path_still_verifies(monkeypatch, bound_app, pg):
    settings = AccessControlSettings()
    pg.add_policy("u1", scopes=["a"])
    spy = _SpyVerifier()

    async def _verify(token):
        spy.called += 1
        return AccessToken(token=token, client_id="u1", scopes=[], claims={})

    spy.verify_token = _verify  # type: ignore[method-assign]
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(spy, settings)
    await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer good"}, path="/x"))
    assert spy.called == 1


# -- step 5b: the per-tag level pass denies through the full authenticate flow -


async def test_step5b_level_miss_and_hard_fence_deny_with_cause(monkeypatch, seeded_role_store, pg):
    # Drive authenticate() end-to-end for a non-admin: a grantable route the governing role
    # holds no level for is a LEVEL_MISS 403, and an admin-only fenced route is a HARD_FENCE
    # 403 — confirming step 5b actually runs the level decision and sets the internal
    # DenialCause (the external response is a generic AuthorizationError either way).
    from tai42_skeleton.access_control.role_gate import DenialCause

    # A non-admin role: the editor base jq admits non-/api/auth paths (so step 5's condition
    # passes and we REACH step 5b), but its grant map is empty, so a grantable route misses.
    await seeded_role_store.create(
        "role",
        "narrow",
        {
            "name": "narrow",
            "description": "",
            "scopes": ["*"],
            "base_tier": "editor",
            "grants": {},
            "condition": {"content": EDITOR_JQ},
            "allow_all": False,
        },
    )

    settings = AccessControlSettings()
    pg.add_policy("ed", scopes=["*"], condition={"content": EDITOR_JQ}, policy_data={"role": "narrow"})
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    backend = auth_backend(TokenTableVerifier({"tok": "ed"}), settings)

    # A grantable read route the narrow role holds no tag for → LEVEL_MISS.
    with pytest.raises(AuthorizationError) as level:
        await authenticate_and_decide(backend, http_connection({"Authorization": "Bearer tok"}, path="/api/tools"))
    assert str(level.value) == "Access Denied"
    assert level.value.cause is DenialCause.LEVEL_MISS

    # An admin-only fenced route → HARD_FENCE regardless of any level. The editor base jq
    # admits this non-/api/auth path, so enforcement reaches step 5b and the fence denies.
    with pytest.raises(AuthorizationError) as fence:
        await authenticate_and_decide(
            backend, http_connection({"Authorization": "Bearer tok"}, path="/api/run-tool", method="POST")
        )
    assert fence.value.cause is DenialCause.HARD_FENCE


async def test_a_scope_without_a_method_is_decided_by_the_ceiling_alone(role_holders_auth_backend):
    # A websocket scope carries no method, and every registered route is served on named ones, so it
    # resolves to no route: the level pass, its fence included, has nothing to act on, and the
    # request is no self-service one.
    async def decide(token: str, path: str, method: str | None):
        conn = http_connection({"Authorization": f"Bearer {token}"}, path=path, method=method)
        return await authenticate_and_decide(role_holders_auth_backend, conn)

    with pytest.raises(AuthorizationError):
        await decide("ed", "/api/marketplace/install", "POST")
    await decide("ed", "/api/marketplace/install", None)
    with pytest.raises(AuthorizationError):
        await decide("ed", "/api/auth/me", None)
    with pytest.raises(AuthorizationError):
        await decide("vw", "/api/marketplace/install", None)
