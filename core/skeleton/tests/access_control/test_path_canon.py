"""Unit behavior of ``access_control.path_canon.canonicalize_path``.

The canonical form is the RAW request target split on ``/``, each segment decoded
ONCE (the single decode the ASGI router / ``RawPathRoute`` applies) then re-encoded for
only ``/`` → ``%2F`` and ``%`` → ``%25``. So a data slash inside a segment stays inside
ONE segment, a double-encoded slash stays distinct from a single one, and the function is
idempotent — canonicalizing a canonical path returns it unchanged.

A stored or configured path folds; a request path the folding would change is refused.
"""

from __future__ import annotations

import pytest

from tai42_skeleton.access_control.path_canon import (
    MalformedPathError,
    canonicalize_path,
    decoded_request_path,
    request_canonical_path,
    sent_path_is_canonical,
    sent_request_path,
    under_prefix,
)

# -- single decode, reversible re-encode -------------------------------------


def test_plain_path_is_identity():
    assert canonicalize_path("/agents/inner/view") == "/agents/inner/view"


def test_encoded_slash_stays_one_segment():
    # ``%2F`` decodes to a data ``/`` that is re-encoded, so the key stays ONE segment
    # (never split into two) — the same form ``RawPathRoute`` keeps for the record doors.
    assert canonicalize_path("/api/states/s/records/agent/a/thread/x%2Fy") == (
        "/api/states/s/records/agent/a/thread/x%2Fy"
    )
    # Lower-case hex is the same slash, normalized to the canonical upper-case escape.
    assert canonicalize_path("/x/a%2fb") == "/x/a%2Fb"


def test_double_encoded_slash_stays_distinct_from_a_single_one():
    # ``%252F`` decodes once to the literal text ``%2F`` (a thread key whose principal
    # itself carried ``/``); it re-encodes to ``%252F`` — distinct from a single ``%2F``.
    assert canonicalize_path("/x/a%252Fb") == "/x/a%252Fb"
    assert canonicalize_path("/x/a%252Fb") != canonicalize_path("/x/a%2Fb")


def test_bare_percent_is_re_encoded_reversibly():
    # A ``%`` (a lone one or an invalid escape) decodes to itself and re-encodes to
    # ``%25`` so the form is reversible and never mistaken for an escape on a second pass.
    assert canonicalize_path("/segment/50%") == "/segment/50%25"
    assert canonicalize_path("/x/%zz") == "/x/%25zz"


def test_canonicalize_is_idempotent():
    for raw in ("/x/a%2Fb", "/x/a%252Fb", "/segment/50%", "/api/../agents", "/files/%2E", "/files/./."):
        once = canonicalize_path(raw)
        assert canonicalize_path(once) == once


# -- NUL / control / backslash rejection (after the single decode) -----------


@pytest.mark.parametrize(
    "path",
    [
        "/agents\x00",
        "/agents\x1f",
        "/agents\x7f",
        "/agents\\admin",
        "/x/a%00b",  # a decoded NUL
        "/x%5Cy",  # a decoded backslash
    ],
)
def test_control_and_backslash_rejected(path):
    with pytest.raises(MalformedPathError, match="NUL, control, or backslash"):
        canonicalize_path(path)


# -- slash collapse + dot-segment resolution (per decoded segment) -----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("//api/x", "/api/x"),  # duplicate leading slash collapses
        ("/a//b///c", "/a/b/c"),  # interior duplicate slashes collapse
        ("/a/b/", "/a/b"),  # trailing slash dropped
        ("/", "/"),  # root preserved
        ("/a/./b", "/a/b"),  # current-dir segment removed
        ("/a/./", "/a"),  # …the one before a trailing slash too
        ("/a/.", "/a/."),  # the "." that ends the path is a segment of its own
        ("/a/%2E", "/a/."),  # …however it is spelled
        ("/api/../agents", "/agents"),  # dot-resolution before any prefix check
        ("/agents/../api/secret", "/api/secret"),  # …and the reverse
        ("/../../etc", "/etc"),  # a ".." that escapes root normalizes to root
        ("/a/%2E%2E/b", "/b"),  # an ENCODED ".." resolves per decoded segment too
    ],
)
def test_slash_and_dot_normalization(raw, expected):
    assert canonicalize_path(raw) == expected


# -- the request path less the mounted root path, decoded and as sent --------


def test_decoded_request_path_reads_the_decoded_path_less_the_mounted_root_path():
    scope = {"raw_path": b"/mount/api/x%2Fy", "path": "/mount/api/x/y", "root_path": "/mount"}
    assert decoded_request_path(scope) == "/api/x/y"
    # A root_path that is not a whole-segment prefix is not stripped.
    assert decoded_request_path({"path": "/mountain/api", "root_path": "/mount"}) == "/mountain/api"


def test_sent_request_path_keeps_the_raw_target_as_sent():
    # Nothing is decoded or collapsed: an encoded slash, a dot segment and a double slash stay.
    scope = {"raw_path": b"/api/records/a%2Fb/./x//y", "path": "/api/records/a/b/x//y"}
    assert sent_request_path(scope) == "/api/records/a%2Fb/./x//y"


def test_sent_request_path_strips_the_mounted_root_path():
    assert sent_request_path({"raw_path": b"/mount/api/x%2Fy", "path": "/mount/api/x/y", "root_path": "/mount"}) == (
        "/api/x%2Fy"
    )
    assert sent_request_path({"raw_path": b"/mount", "path": "/mount", "root_path": "/mount"}) == ""


@pytest.mark.parametrize(
    ("raw", "path", "root_path", "sent"),
    [
        (b"/%6Dount/api/x%2Fy", "/mount/api/x/y", "/mount", "/api/x%2Fy"),
        (b"/mount%2Fsub/api/x", "/mount/sub/api/x", "/mount/sub", "/api/x"),
        (b"/%6Dount", "/mount", "/mount", ""),
        (b"/my%20app/api/x", "/my app/api/x", "/my app", "/api/x"),
        # A segment that decodes to more than the mount's is no mount prefix.
        (b"/%6Dountain/api", "/mountain/api", "/mount", "/%6Dountain/api"),
        # Decoded once: ``%256Dount`` is the text ``%6Dount``, not the mount.
        (b"/%256Dount/api", "/%6Dount/api", "/mount", "/%256Dount/api"),
    ],
)
def test_a_root_path_sent_encoded_is_stripped_as_the_router_strips_it(raw, path, root_path, sent):
    assert sent_request_path({"raw_path": raw, "path": path, "root_path": root_path}) == sent


def test_sent_request_path_falls_back_to_the_decoded_path_when_no_raw():
    assert sent_request_path({"path": "/mount/api/s", "root_path": "/mount"}) == "/api/s"


def test_sent_request_path_is_none_for_a_non_ascii_raw_target():
    assert sent_request_path({"raw_path": "/x/café".encode(), "path": "/x/café"}) is None


# -- request_canonical_path from the raw scope target ------------------------


def test_request_canonical_path_reads_the_raw_target():
    scope = {"raw_path": b"/api/states/s/records/agent/a/thread/x%2Fy", "path": "/decoded/ignored"}
    assert request_canonical_path(scope) == "/api/states/s/records/agent/a/thread/x%2Fy"


def test_request_canonical_path_falls_back_to_decoded_path_when_no_raw():
    assert request_canonical_path({"path": "/api/states/s"}) == "/api/states/s"


def test_request_canonical_path_strips_the_mounted_root_path_like_the_router():
    scope = {
        "raw_path": b"/mount/api/states/s/records/agent/a/thread/x%2Fy",
        "path": "/mount/api/states/s/records/agent/a/thread/x/y",
        "root_path": "/mount",
    }
    assert request_canonical_path(scope) == "/api/states/s/records/agent/a/thread/x%2Fy"
    assert request_canonical_path({"path": "/mount/api/states/s", "root_path": "/mount"}) == "/api/states/s"
    # A root_path that is not a whole-segment prefix is not stripped.
    assert request_canonical_path({"raw_path": b"/mountain/api", "root_path": "/mount"}) == "/mountain/api"


def test_request_canonical_path_rejects_non_ascii_raw_target():
    with pytest.raises(MalformedPathError):
        request_canonical_path({"raw_path": "/x/café".encode(), "path": "/x"})


@pytest.mark.parametrize(
    "raw",
    [
        "/api/things/../login",
        "/api/things/%2E%2E/login",
        "/api/things/.%2e/login",
        "/api/things/..",
        "/api//things",
        "//api/things",
        "/api/things//",
        "//",
        "/api/./things",
        "/api/%2E/things",
        "/api/things/./",
    ],
)
def test_a_request_path_the_folding_would_change_is_refused(raw):
    # The router serves the path as sent, so a segment the canonical form drops would let the
    # decision be made on another route than the one served.
    with pytest.raises(MalformedPathError, match="empty or dot segment"):
        request_canonical_path({"raw_path": raw.encode("ascii"), "path": raw})


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("", "/"),
        ("/", "/"),
        ("/api/things/", "/api/things"),
        ("/api/files/.", "/api/files/."),
        ("/api/files/%2E", "/api/files/."),
        ("/api/files/...", "/api/files/..."),
        ("/api/x/..%2Fy", "/api/x/..%2Fy"),
    ],
)
def test_a_request_path_keeps_one_trailing_slash_and_a_final_dot(raw, canonical):
    assert request_canonical_path({"raw_path": raw.encode("ascii"), "path": raw}) == canonical


# -- segment-aware prefix helper ---------------------------------------------


def test_under_prefix_is_segment_aware():
    assert under_prefix("/api", "/api") is True
    assert under_prefix("/api/x", "/api") is True
    assert under_prefix("/apiary", "/api") is False


_PREFIX_CASES = [
    ("/api", "/api", True),
    ("/api/x", "/api", True),
    ("/apiary", "/api", False),
    ("/app", "/app", True),
    ("/app/x", "/app", True),
    ("/apple/x", "/app", False),
    ("/", "/api", False),
]


@pytest.mark.parametrize(("path", "prefix", "expected"), _PREFIX_CASES)
def test_every_segment_prefix_site_agrees_with_under_prefix(path: str, prefix: str, expected: bool):
    # The boot audits, the settings overlap check and the reserved-pin test all answer the
    # one segment-prefix question through ``under_prefix``, so they cannot drift apart.
    from tai42_skeleton.access_control.settings import _prefix_overlaps
    from tai42_skeleton.access_control.startup import _under_prefixes

    assert under_prefix(path, prefix) is expected
    assert _under_prefixes(path, (prefix,)) is expected
    assert _under_prefixes(path, ("/elsewhere", prefix)) is expected
    assert _prefix_overlaps(path, prefix) is (under_prefix(path, prefix) or under_prefix(prefix, path))


# -- sent_path_is_canonical ---------------------------------------------------


def _scope(raw: str | None, path: str, root_path: str = "") -> dict:
    scope: dict = {"type": "http", "path": path, "root_path": root_path}
    if raw is not None:
        scope["raw_path"] = raw.encode("ascii")
    return scope


@pytest.mark.parametrize(
    "raw",
    ["/mcp", "/mcp/", "/messages/", "/app/svc", "/app/svc/messages/", "/", "/api/states/a%2Fb", "/x%25y"],
)
def test_a_path_sent_in_canonical_form_is_canonical(raw: str) -> None:
    assert sent_path_is_canonical(_scope(raw, raw)) is True


@pytest.mark.parametrize(
    "raw",
    [
        "/api/storage/dirs/../../../mcp",
        "/app//svc",
        "/app/./svc",
        "/app/svc/..",
        "/app/%73vc",
        "/app/svc%2f",
        "/mcp//",
        "//",
        "/a/%2e%2e/mcp",
    ],
)
def test_a_path_sent_in_another_spelling_is_not_canonical(raw: str) -> None:
    assert sent_path_is_canonical(_scope(raw, raw)) is False


def test_the_mounted_root_path_is_stripped_before_the_comparison() -> None:
    assert sent_path_is_canonical(_scope("/host/app/svc/sse", "/host/app/svc/sse", root_path="/host/app")) is True
    assert sent_path_is_canonical(_scope("/host/app//svc", "/host/app//svc", root_path="/host/app")) is False
    # A request at the mount root itself is the canonical root.
    assert sent_path_is_canonical(_scope("/host", "/host", root_path="/host")) is True


def test_without_a_raw_target_the_decoded_path_is_compared() -> None:
    assert sent_path_is_canonical(_scope(None, "/mcp")) is True
    assert sent_path_is_canonical(_scope(None, "/a/../mcp")) is False


def test_a_target_with_no_canonical_form_is_not_canonical() -> None:
    assert sent_path_is_canonical(_scope("/a%00b", "/a\x00b")) is False
    assert sent_path_is_canonical({"type": "http", "path": "/x", "raw_path": "/é".encode()}) is False
