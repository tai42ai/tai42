"""The request path's forms — as sent, as decoded, and canonical — each read in one place.

A route or middleware that matches a path itself reads the sent or decoded form here,
with a mounted ``root_path`` stripped as an ordinary route strips it. Access control
decides on the canonical form alone, which differs from the decoded form an ordinary
route matches wherever a segment carries an encoded slash.

Every access-control path check — the ``/api``/``/mcp`` exclusion, the reserved-set
membership test, and the route-table match — runs on the ONE canonical form, so two
checks can never disagree on the shape of a path. The prefix helper is SEGMENT-aware:
``/api`` guards ``/api`` and ``/api/...`` but never ``/apiary``.

The canonical form is the RAW request path split on ``/``, each segment
percent-decoded exactly ONCE — the single decode the ASGI router applies to an ordinary
segment and a raw-path-matched route applies to a record ``{key}`` — then re-encoded
for only two bytes: ``/`` → ``%2F`` and ``%`` → ``%25``. The re-encode is reversible,
so a data slash inside a segment stays inside ONE segment (never a separator) and
``%252F`` (a double-encoded slash — a thread key whose principal itself carries ``/``)
stays distinguishable from ``%2F`` (a single encoded slash). The result is idempotent:
canonicalizing a canonical path returns it unchanged, so a layer may re-canonicalize
freely.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote

# The one escape a canonical segment may carry that a plain Starlette route does NOT
# reproduce: Starlette matches on the once-decoded ``scope["path"]``, where ``%2F`` has
# become ``/`` and split the segment. Only a raw-path-matched route keeps such a key to
# one segment, so a canonical path carrying this escape may resolve to nothing else.
ENCODED_SLASH = "%2F"


class MalformedPathError(ValueError):
    """A request path that cannot be reasoned about safely.

    After its single decode a segment carries a NUL byte, an ASCII control char,
    or a backslash, or the raw target is not ASCII. The classifier treats it as
    fail-closed (never the SPA shell) and logs it; settings validation treats it
    as a config error.
    """


def canonicalize_path(path: str) -> str:
    r"""The single canonical form of ``path``.

    ``path`` is the RAW (undecoded) request target, a registered route template, or an
    already-canonical path (this function is idempotent). Each ``/``-separated segment is
    percent-decoded ONCE — the same single decode the ASGI router / ``RawPathRoute``
    applies — then re-encoded for only ``/`` → ``%2F`` and ``%`` → ``%25`` so a data
    slash never reads as a separator and a double-encoded slash stays distinct from a
    single one.

    1. Decode each segment once. A decoded NUL, ASCII control char (``\\x00``-``\\x1f``,
       ``\\x7f``), or backslash raises :class:`MalformedPathError` rather than being
       coerced into something servable.
    2. Collapse duplicate slashes and resolve ``.``/``..`` per DECODED segment, never
       letting a ``..`` walk above root (an escaping ``..`` normalizes to root).
    3. Re-encode each surviving segment reversibly (``%`` first, then ``/``).

    The result is an absolute, slash-collapsed, dot-resolved path with no trailing
    slash (except root ``/``). Case is preserved — the API is mounted lowercase, so
    case-sensitivity is intentional.
    """
    segments: list[str] = []
    for raw_segment in path.split("/"):
        decoded = unquote(raw_segment)
        for ch in decoded:
            code = ord(ch)
            if ch == "\\" or code < 0x20 or code == 0x7F:
                raise MalformedPathError(f"path {path!r} contains a NUL, control, or backslash byte")
        if decoded in ("", "."):
            # "" is a duplicate/leading/trailing slash; "." is the current dir.
            continue
        if decoded == "..":
            if segments:
                segments.pop()
            # A ".." with nothing to pop escapes root — drop it (normalize to root).
            continue
        segments.append(decoded.replace("%", "%25").replace("/", "%2F"))
    return "/" + "/".join(segments)


def decoded_request_path(scope: Mapping[str, Any]) -> str:
    """The path an ordinary route matches: the once-decoded ``scope["path"]`` less any mounted ``root_path``."""
    return strip_root_path(scope["path"], scope.get("root_path", ""))


def sent_request_path(scope: Mapping[str, Any]) -> str | None:
    """The request's path as sent: the raw target with any mounted ``root_path`` stripped.

    Reads ``scope["raw_path"]``, where a percent-encoded slash inside a segment is still
    encoded, and falls back to :func:`decoded_request_path` when the ASGI server supplies
    no ``raw_path`` (no encoded slash can then be present to lose). ``None`` when the raw
    target is not ASCII: it is no well-formed request path.
    """
    raw = scope.get("raw_path")
    if raw is None:
        return decoded_request_path(scope)
    try:
        target = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    return strip_root_path(target, scope.get("root_path", ""))


def request_canonical_path(scope: Mapping[str, Any]) -> str:
    """The canonical form of the CURRENT request's path, built from :func:`sent_request_path`.

    The raw target keeps a percent-encoded slash inside a segment (a state record ``{key}``)
    to ONE segment — the SAME form the raw-path router matches. A non-ASCII raw target
    raises :class:`MalformedPathError` (fail-closed).
    """
    sent = sent_request_path(scope)
    if sent is None:
        raise MalformedPathError("raw request path is not ASCII")
    return canonicalize_path(sent)


def sent_path_is_canonical(scope: Mapping[str, Any]) -> bool:
    """Whether the request's path, as sent, is already the canonical form every access decision reads.

    Compares :func:`sent_request_path` with :func:`request_canonical_path`'s result. They may
    differ by one trailing slash at most; a ``.`` or ``..`` segment, an empty segment, or a
    segment the canonical form would decode makes the request non-canonical, and so does a
    target with no canonical form at all. A consumer that serves the path as sent uses this
    to serve exactly the path the gate decided on.
    """
    sent = sent_request_path(scope)
    if sent is None:
        return False
    sent = sent or "/"
    try:
        canonical = canonicalize_path(sent)
    except MalformedPathError:
        return False
    return sent == canonical or (canonical != "/" and sent == f"{canonical}/")


def strip_root_path(path: str, root_path: str) -> str:
    """``path`` with a mounted ``root_path`` prefix removed, as Starlette's ``get_route_path`` does.

    ``root_path`` is a mount literal without percent-encoding, so the plain prefix
    strip keeps the remainder — an encoded slash inside a parameter included — intact.
    """
    if not root_path or not path.startswith(root_path):
        return path
    if path == root_path:
        return ""
    if path[len(root_path)] == "/":
        return path[len(root_path) :]
    return path


def under_prefix(path: str, prefix: str) -> bool:
    """Whether ``path`` is ``prefix`` itself or a path-segment descendant of it.

    Equivalent to ``path == prefix or path.startswith(prefix + "/")``. Segment-aware,
    never a bare ``startswith`` (which would leak ``/apiary`` past a ``/api`` guard).
    """
    return path == prefix or path.startswith(f"{prefix}/")
