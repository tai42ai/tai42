"""Tests for :mod:`tai42_kit.net.jwt` driven against a real loopback OIDC issuer.

RSA keypairs are generated in-test via joserfc and the issuer's discovery + JWKS
are served by the ``oidc_server`` fixture, so the whole suite runs with zero real
network I/O.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from joserfc import jws
from joserfc import jwt as joserfc_jwt
from joserfc.jwk import RSAKey

from tai42_kit.net.jwt import (
    JwksCache,
    JwksFetchError,
    JwtVerifyError,
    OidcDiscovery,
    fetch_discovery,
    looks_like_jwt,
    verify_jwt,
)

from .conftest import UNPACKED_BYTES, EncodedServer, peak_memory_of


def _make_key(kid: str) -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": kid})


def _jwks(*keys: RSAKey) -> dict[str, Any]:
    return {"keys": [key.as_dict(private=False) for key in keys]}


def _sign(key: RSAKey, claims: dict[str, Any], *, kid: str, alg: str = "RS256") -> str:
    return joserfc_jwt.encode({"alg": alg, "kid": kid}, claims, key)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _valid_claims(**overrides: Any) -> dict[str, Any]:
    claims: dict[str, Any] = {
        "iss": "https://issuer.test",
        "aud": "client-1",
        "sub": "subject-1",
        "exp": int(time.time()) + 3600,
    }
    claims.update(overrides)
    return claims


# --- looks_like_jwt ---------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("aaa.bbb.ccc", True),
        ("eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln", True),
        ("sk-abc123", False),
        ("tai-sess-abc123", False),
        ("aaa.bbb", False),
        ("aaa.bbb.ccc.ddd", False),
        ("aaa..ccc", False),
        ("", False),
        ("aaa.bbb.ccc ", False),
    ],
)
def test_looks_like_jwt_truth_table(token: str, expected: bool) -> None:
    assert looks_like_jwt(token) is expected


# --- discovery --------------------------------------------------------------


def _configure_discovery(server: Any, *, issuer: str | None = None, extra: dict[str, Any] | None = None) -> str:
    resolved: str = issuer if issuer is not None else server.base_url
    server.set_json(
        "/.well-known/openid-configuration",
        {
            "issuer": resolved,
            "jwks_uri": f"{server.base_url}/jwks",
            "authorization_endpoint": f"{server.base_url}/authorize",
            "token_endpoint": f"{server.base_url}/token",
            "userinfo_endpoint": f"{server.base_url}/userinfo",
            **(extra or {}),
        },
    )
    return resolved


async def test_fetch_discovery_happy(oidc_server: Any) -> None:
    _configure_discovery(oidc_server)
    discovery = await fetch_discovery(oidc_server.base_url)
    assert isinstance(discovery, OidcDiscovery)
    assert discovery.issuer == oidc_server.base_url
    assert discovery.jwks_uri == f"{oidc_server.base_url}/jwks"
    assert discovery.userinfo_endpoint == f"{oidc_server.base_url}/userinfo"


async def test_fetch_discovery_trailing_slash_issuer(oidc_server: Any) -> None:
    # The well-known path is appended to the rstripped issuer; a trailing slash
    # in the configured issuer must not produce a doubled slash that 404s.
    issuer = oidc_server.base_url + "/"
    _configure_discovery(oidc_server, issuer=issuer)
    discovery = await fetch_discovery(issuer)
    assert "//.well-known" not in oidc_server.requests[0]
    assert discovery.jwks_uri == f"{oidc_server.base_url}/jwks"


async def test_fetch_discovery_issuer_mismatch(oidc_server: Any) -> None:
    _configure_discovery(oidc_server, issuer="https://evil.test")
    with pytest.raises(JwksFetchError, match="does not match the configured issuer"):
        await fetch_discovery(oidc_server.base_url)


async def test_fetch_discovery_missing_field(oidc_server: Any) -> None:
    oidc_server.set_json(
        "/.well-known/openid-configuration",
        {"issuer": oidc_server.base_url, "authorization_endpoint": "a", "token_endpoint": "t"},
    )
    with pytest.raises(JwksFetchError, match="jwks_uri"):
        await fetch_discovery(oidc_server.base_url)


async def test_fetch_discovery_redirect(oidc_server: Any) -> None:
    oidc_server.set_route("/.well-known/openid-configuration", location="https://elsewhere.test/")
    with pytest.raises(JwksFetchError, match="redirect"):
        await fetch_discovery(oidc_server.base_url)


async def test_fetch_discovery_size_cap(oidc_server: Any) -> None:
    oidc_server.set_route("/.well-known/openid-configuration", body=b"x" * 500)
    with pytest.raises(JwksFetchError, match="size cap"):
        await fetch_discovery(oidc_server.base_url, max_bytes=100)


async def test_fetch_discovery_refuses_a_compressed_body_before_it_is_unpacked_whole(
    unpacking_server: EncodedServer,
) -> None:
    async def _fetch() -> None:
        with pytest.raises(JwksFetchError, match="size cap"):
            await fetch_discovery(unpacking_server.base_url)

    assert await peak_memory_of(_fetch) < UNPACKED_BYTES // 4
    assert unpacking_server.accepted == ["gzip, deflate"]


async def test_fetch_discovery_bad_status(oidc_server: Any) -> None:
    oidc_server.set_route("/.well-known/openid-configuration", status=500, body=b"boom")
    with pytest.raises(JwksFetchError, match="status 500"):
        await fetch_discovery(oidc_server.base_url)


async def test_fetch_discovery_bad_json(oidc_server: Any) -> None:
    oidc_server.set_route("/.well-known/openid-configuration", body=b"not json")
    with pytest.raises(JwksFetchError, match="failed: JSONDecodeError"):
        await fetch_discovery(oidc_server.base_url)


async def test_fetch_discovery_http_non_loopback_rejected() -> None:
    with pytest.raises(JwksFetchError, match="https is required"):
        await fetch_discovery("http://issuer.example.com")


async def test_fetch_discovery_non_object_json(oidc_server: Any) -> None:
    oidc_server.set_route("/.well-known/openid-configuration", body=b"[1, 2, 3]")
    with pytest.raises(JwksFetchError, match="not a JSON object"):
        await fetch_discovery(oidc_server.base_url)


async def test_fetch_discovery_without_userinfo(oidc_server: Any) -> None:
    oidc_server.set_json(
        "/.well-known/openid-configuration",
        {
            "issuer": oidc_server.base_url,
            "jwks_uri": f"{oidc_server.base_url}/jwks",
            "authorization_endpoint": f"{oidc_server.base_url}/authorize",
            "token_endpoint": f"{oidc_server.base_url}/token",
        },
    )
    discovery = await fetch_discovery(oidc_server.base_url)
    assert discovery.userinfo_endpoint is None


async def test_fetch_discovery_end_session_endpoint(oidc_server: Any) -> None:
    _configure_discovery(oidc_server, extra={"end_session_endpoint": f"{oidc_server.base_url}/logout"})
    discovery = await fetch_discovery(oidc_server.base_url)
    assert discovery.end_session_endpoint == f"{oidc_server.base_url}/logout"


async def test_fetch_discovery_without_end_session_endpoint(oidc_server: Any) -> None:
    _configure_discovery(oidc_server)
    discovery = await fetch_discovery(oidc_server.base_url)
    assert discovery.end_session_endpoint is None


async def test_fetch_discovery_non_string_end_session_endpoint(oidc_server: Any) -> None:
    _configure_discovery(oidc_server, extra={"end_session_endpoint": 42})
    with pytest.raises(JwksFetchError, match="non-string 'end_session_endpoint'"):
        await fetch_discovery(oidc_server.base_url)


async def test_fetch_discovery_transport_error() -> None:
    # A closed loopback port: the connection is refused.
    with pytest.raises(JwksFetchError, match="failed: ConnectError"):
        await fetch_discovery("http://127.0.0.1:1", timeout=1.0)


# --- JWKS cache -------------------------------------------------------------


async def test_jwks_cache_hit_fetches_once(oidc_server: Any) -> None:
    key = _make_key("k1")
    oidc_server.set_json("/jwks", _jwks(key))
    cache = JwksCache(f"{oidc_server.base_url}/jwks")
    first = await cache.get_key("k1", "RS256")
    second = await cache.get_key("k1", "RS256")
    assert first is second
    assert oidc_server.requests.count("/jwks") == 1


async def test_jwks_cache_unknown_kid_refetches_and_rotates(oidc_server: Any) -> None:
    k1 = _make_key("k1")
    oidc_server.set_json("/jwks", _jwks(k1))
    cache = JwksCache(f"{oidc_server.base_url}/jwks")
    await cache.get_key("k1", "RS256")
    assert oidc_server.requests.count("/jwks") == 1

    # Issuer rotates in k2; the unknown kid forces exactly one refetch.
    k2 = _make_key("k2")
    oidc_server.set_json("/jwks", _jwks(k1, k2))
    rotated = await cache.get_key("k2", "RS256")
    assert rotated.kid == "k2"
    assert oidc_server.requests.count("/jwks") == 2


async def test_jwks_cache_unknown_kid_within_cooldown_no_refetch(oidc_server: Any) -> None:
    k1 = _make_key("k1")
    oidc_server.set_json("/jwks", _jwks(k1))
    cache = JwksCache(f"{oidc_server.base_url}/jwks")

    # First unknown kid: initial populate (1) + one forced refetch (2), still miss.
    with pytest.raises(JwtVerifyError, match="after a JWKS refetch"):
        await cache.get_key("missing-1", "RS256")
    assert oidc_server.requests.count("/jwks") == 2

    # Second unknown kid inside the cooldown: refused with no further fetch.
    with pytest.raises(JwtVerifyError, match="within its"):
        await cache.get_key("missing-2", "RS256")
    assert oidc_server.requests.count("/jwks") == 2


async def test_jwks_cache_unknown_kid_after_a_failed_refetch_is_a_fetch_failure(oidc_server: Any) -> None:
    k1 = _make_key("k1")
    oidc_server.set_json("/jwks", _jwks(k1))
    cache = JwksCache(f"{oidc_server.base_url}/jwks")
    await cache.get_key("k1", "RS256")

    # The refetch the unknown kid forces fails, so the issuer never answered for a newer key.
    oidc_server.set_route("/jwks", status=500)
    with pytest.raises(JwksFetchError, match="status 500"):
        await cache.get_key("k2", "RS256")

    # Inside the cooldown nothing is fetched, and the unknown kid is still not judged.
    with pytest.raises(JwksFetchError, match="refetch failed"):
        await cache.get_key("k2", "RS256")
    assert oidc_server.requests.count("/jwks") == 2
    assert (await cache.get_key("k1", "RS256")).kid == "k1"


async def test_jwks_cache_ttl_refresh(oidc_server: Any) -> None:
    k1 = _make_key("k1")
    oidc_server.set_json("/jwks", _jwks(k1))
    cache = JwksCache(f"{oidc_server.base_url}/jwks", ttl_seconds=0.0)
    await cache.get_key("k1", "RS256")
    await cache.get_key("k1", "RS256")
    # A zero TTL means every lookup re-reads the JWKS.
    assert oidc_server.requests.count("/jwks") == 2


@pytest.mark.parametrize(
    "odd_key",
    [
        {"kty": "EC", "crv": "BP-256", "x": "AAAA", "y": "AAAA", "kid": "odd"},
        {"kty": "AKP", "alg": "ML-DSA-44", "pub": "AAAA", "kid": "odd"},
        {"kty": "RSA", "kid": "odd"},
        "not a key",
    ],
)
async def test_an_unusable_key_is_passed_over_with_a_log_line_and_the_others_work(
    oidc_server: Any, caplog: pytest.LogCaptureFixture, odd_key: Any
) -> None:
    good = _make_key("k1")
    oidc_server.set_json("/jwks", {"keys": [odd_key, *_jwks(good)["keys"]]})
    cache = JwksCache(f"{oidc_server.base_url}/jwks")
    token = _sign(good, _valid_claims(), kid="k1")
    with caplog.at_level("WARNING", logger="tai42_kit.net.jwt"):
        claims = await verify_jwt(token, jwks=cache, issuer="https://issuer.test", audience="client-1")
    assert claims["sub"] == "subject-1"
    [line] = [r.getMessage() for r in caplog.records if r.name == "tai42_kit.net.jwt"]
    assert "passed over" in line


@pytest.mark.parametrize("document", [{}, {"keys": []}, {"keys": "k1"}, {"keys": {"kid": "k1"}}])
async def test_a_document_that_holds_no_key_is_not_a_key_set(oidc_server: Any, document: dict[str, Any]) -> None:
    oidc_server.set_json("/jwks", document)
    with pytest.raises(JwksFetchError, match="not a valid key set"):
        await JwksCache(f"{oidc_server.base_url}/jwks").get_key("k1", "RS256")


async def test_jwks_cache_malformed_document(oidc_server: Any) -> None:
    oidc_server.set_json("/jwks", {"keys": [{"kty": "RSA", "kid": "broken"}]})
    cache = JwksCache(f"{oidc_server.base_url}/jwks")
    with pytest.raises(JwksFetchError, match="not a valid key set"):
        await cache.get_key("broken", "RS256")


# --- what a fetch cannot read or reach ---------------------------------------


async def _fetch_discovery(address: str) -> None:
    await fetch_discovery(address)


async def _fetch_key_set(address: str) -> None:
    await JwksCache(address).get_key("k1", "RS256")


@pytest.mark.parametrize(
    ("fetch", "path"),
    [
        pytest.param(_fetch_discovery, "/.well-known/openid-configuration", id="discovery"),
        pytest.param(_fetch_key_set, "", id="key-set"),
    ],
)
@pytest.mark.parametrize(
    "body",
    [
        pytest.param("<p>gewartet für kurze Zeit</p>".encode("latin-1"), id="not-utf-8"),
        pytest.param(b'{"keys":' + b"9" * 5_000 + b"}", id="integer-past-the-digit-limit"),
        pytest.param(b"[" * 60_000, id="nested-past-the-parsers-depth"),
    ],
)
async def test_a_document_that_cannot_be_read_is_a_fetch_failure(
    oidc_server: Any, fetch: Callable[[str], Awaitable[None]], path: str, body: bytes
) -> None:
    address = f"{oidc_server.base_url}/issuer"
    oidc_server.set_route(f"/issuer{path}", body=body)
    with pytest.raises(JwksFetchError):
        await fetch(address)
    assert oidc_server.requests == [f"/issuer{path}"]


@pytest.mark.parametrize(
    "fetch", [pytest.param(_fetch_discovery, id="discovery"), pytest.param(_fetch_key_set, id="key-set")]
)
@pytest.mark.parametrize(
    "address",
    [
        pytest.param("https://[bad", id="unclosed-bracket"),
        pytest.param("https://\u2100.test", id="host-refused-by-normalization"),
        pytest.param("https://issuer.test:port", id="port-not-a-number"),
        pytest.param("https://issuer.test/\x00", id="control-character"),
        pytest.param("https://issuer.test/\ud800", id="lone-surrogate"),
        pytest.param("https://xn--a", id="malformed-punycode-host"),
    ],
)
async def test_an_address_that_cannot_be_fetched_is_a_fetch_failure(
    fetch: Callable[[str], Awaitable[None]], address: str
) -> None:
    with pytest.raises(JwksFetchError):
        await fetch(address)


# --- verify_jwt -------------------------------------------------------------


@pytest.fixture
def issuer_key() -> RSAKey:
    return _make_key("k1")


@pytest.fixture
def jwks_cache(oidc_server: Any, issuer_key: RSAKey) -> JwksCache:
    oidc_server.set_json("/jwks", _jwks(issuer_key))
    return JwksCache(f"{oidc_server.base_url}/jwks")


async def test_verify_jwt_happy(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(), kid="k1")
    claims = await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")
    assert claims["sub"] == "subject-1"
    assert claims["iss"] == "https://issuer.test"


async def test_verify_jwt_aud_list(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(aud=["client-1", "other"]), kid="k1")
    claims = await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")
    assert claims["aud"] == ["client-1", "other"]


async def test_verify_jwt_passes_when_aud_matches_the_second_of_two_audiences(
    jwks_cache: JwksCache, issuer_key: RSAKey
) -> None:
    token = _sign(issuer_key, _valid_claims(aud="https://mcp.example/mcp"), kid="k1")
    claims = await verify_jwt(
        token, jwks=jwks_cache, issuer="https://issuer.test", audience=("client-1", "https://mcp.example/mcp")
    )
    assert claims["aud"] == "https://mcp.example/mcp"


async def test_verify_jwt_fails_when_aud_matches_none_of_the_audiences(
    jwks_cache: JwksCache, issuer_key: RSAKey
) -> None:
    token = _sign(issuer_key, _valid_claims(aud=["someone-else", "another"]), kid="k1")
    with pytest.raises(JwtVerifyError, match="claims verification failed"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience=["client-1", "client-2"])


async def test_verify_jwt_refuses_an_empty_audience_sequence(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    # An empty set of acceptable audiences would accept every token; it is a caller error.
    token = _sign(issuer_key, _valid_claims(), kid="k1")
    with pytest.raises(ValueError, match="audience"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience=())


async def test_verify_jwt_single_string_audience_is_one_value_not_characters(
    jwks_cache: JwksCache, issuer_key: RSAKey
) -> None:
    # A string is itself a sequence of characters: "c" must not match the audience "client-1".
    token = _sign(issuer_key, _valid_claims(aud="c"), kid="k1")
    with pytest.raises(JwtVerifyError, match="claims verification failed"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_alg_none_rejected(jwks_cache: JwksCache) -> None:
    header = _b64url(json.dumps({"alg": "none", "kid": "k1"}).encode())
    payload = _b64url(json.dumps(_valid_claims()).encode())
    token = f"{header}.{payload}."
    # An empty third segment is not base64url-shaped, so the structural gate trips
    # first; a token with a bogus signature segment still fails on the alg check.
    forged = f"{header}.{payload}.{_b64url(b'sig')}"
    with pytest.raises(JwtVerifyError, match="not a structurally valid JWT"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")
    with pytest.raises(JwtVerifyError, match="alg 'none' is not in the allowed"):
        await verify_jwt(forged, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_alg_outside_allowlist(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(), kid="k1")
    with pytest.raises(JwtVerifyError, match="not in the allowed"):
        await verify_jwt(
            token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1", allowed_algs=("ES256",)
        )


async def test_verify_jwt_missing_kid(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    header = _b64url(json.dumps({"alg": "RS256"}).encode())
    payload = _b64url(json.dumps(_valid_claims()).encode())
    token = f"{header}.{payload}.{_b64url(b'sig')}"
    with pytest.raises(JwtVerifyError, match="missing a 'kid'"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_malformed_header(jwks_cache: JwksCache) -> None:
    token = f"{_b64url(b'not-json')}.{_b64url(b'x')}.{_b64url(b'sig')}"
    with pytest.raises(JwtVerifyError, match="header is not valid base64url JSON"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_header_nested_past_the_parsers_depth(jwks_cache: JwksCache) -> None:
    header = base64.urlsafe_b64encode(b"[" * 100_000).rstrip(b"=").decode()
    with pytest.raises(JwtVerifyError, match="header is not valid base64url JSON"):
        await verify_jwt(f"{header}.e30.sig", jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


def _unsigned(crit: Any) -> str:
    header = json.dumps({"alg": "RS256", "kid": "k1", "crit": crit}).encode()
    return f"{_b64url(header)}.{_b64url(b'{}')}.{_b64url(b'sig')}"


@pytest.mark.parametrize(
    "token_for",
    [
        pytest.param(lambda _key: _unsigned(5), id="crit-number"),
        pytest.param(lambda _key: _unsigned(None), id="crit-null"),
        pytest.param(lambda _key: _unsigned([5]), id="crit-list-of-a-number"),
        pytest.param(lambda _key: _unsigned([[]]), id="crit-list-of-a-list"),
        pytest.param(
            lambda key: jws.serialize_compact({"alg": "RS256", "kid": "k1"}, b"[" * 40_000 + b"]" * 40_000, key),
            id="signed-payload-nested-past-the-parsers-depth",
        ),
    ],
)
async def test_verify_jwt_refuses_a_token_the_library_cannot_read(
    jwks_cache: JwksCache, issuer_key: RSAKey, token_for: Callable[[RSAKey], str]
) -> None:
    with pytest.raises(JwtVerifyError):
        await verify_jwt(token_for(issuer_key), jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_header_not_object(jwks_cache: JwksCache) -> None:
    header = _b64url(json.dumps(["not", "an", "object"]).encode())
    token = f"{header}.{_b64url(b'x')}.{_b64url(b'sig')}"
    with pytest.raises(JwtVerifyError, match="header is not a JSON object"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_bad_signature(jwks_cache: JwksCache) -> None:
    # A different private key under the same kid the JWKS advertises.
    impostor = _make_key("k1")
    token = _sign(impostor, _valid_claims(), kid="k1")
    with pytest.raises(JwtVerifyError, match="signature verification failed"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_wrong_issuer(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(iss="https://evil.test"), kid="k1")
    with pytest.raises(JwtVerifyError, match="claims verification failed"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_wrong_audience(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(aud="someone-else"), kid="k1")
    with pytest.raises(JwtVerifyError, match="claims verification failed"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_expired_beyond_leeway(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(exp=int(time.time()) - 300), kid="k1")
    with pytest.raises(JwtVerifyError, match="claims verification failed"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_expired_within_leeway_passes(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(exp=int(time.time()) - 30), kid="k1")
    claims = await verify_jwt(
        token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1", leeway_seconds=60.0
    )
    assert claims["sub"] == "subject-1"


async def test_verify_jwt_nbf_in_future(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(nbf=int(time.time()) + 3600), kid="k1")
    with pytest.raises(JwtVerifyError, match="claims verification failed"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_missing_exp(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    claims = _valid_claims()
    del claims["exp"]
    token = _sign(issuer_key, claims, kid="k1")
    with pytest.raises(JwtVerifyError, match="claims verification failed"):
        await verify_jwt(token, jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")


async def test_verify_jwt_unknown_kid_refetch_success(oidc_server: Any) -> None:
    k1 = _make_key("k1")
    oidc_server.set_json("/jwks", _jwks(k1))
    cache = JwksCache(f"{oidc_server.base_url}/jwks")
    await cache.get_key("k1", "RS256")

    k2 = _make_key("k2")
    oidc_server.set_json("/jwks", _jwks(k1, k2))
    token = _sign(k2, _valid_claims(), kid="k2")
    claims = await verify_jwt(token, jwks=cache, issuer="https://issuer.test", audience="client-1")
    assert claims["sub"] == "subject-1"


async def test_verify_jwt_nonce_matching(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(nonce="expected-nonce"), kid="k1")
    claims = await verify_jwt(
        token,
        jwks=jwks_cache,
        issuer="https://issuer.test",
        audience="client-1",
        expected_nonce="expected-nonce",
    )
    assert claims["nonce"] == "expected-nonce"


async def test_verify_jwt_nonce_missing_rejected(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(), kid="k1")
    with pytest.raises(JwtVerifyError, match="nonce"):
        await verify_jwt(
            token,
            jwks=jwks_cache,
            issuer="https://issuer.test",
            audience="client-1",
            expected_nonce="expected-nonce",
        )


async def test_verify_jwt_nonce_mismatch_rejected(jwks_cache: JwksCache, issuer_key: RSAKey) -> None:
    token = _sign(issuer_key, _valid_claims(nonce="other"), kid="k1")
    with pytest.raises(JwtVerifyError, match="nonce"):
        await verify_jwt(
            token,
            jwks=jwks_cache,
            issuer="https://issuer.test",
            audience="client-1",
            expected_nonce="expected-nonce",
        )


async def test_verify_jwt_non_jwt_rejected(jwks_cache: JwksCache) -> None:
    with pytest.raises(JwtVerifyError, match="not a structurally valid JWT"):
        await verify_jwt("sk-abc123", jwks=jwks_cache, issuer="https://issuer.test", audience="client-1")
