"""The request path's forms — as sent, as decoded, and canonical — each read in one place.

A route or middleware that matches a path itself reads the sent or decoded form here,
with a mounted ``root_path`` stripped as an ordinary route strips it.

On a request, access control's prefix checks, its stored route rows and its policy conditions
read the ONE canonical form of its path. Which route answers it is asked of the ROUTED form
(:func:`routed_path`), the canonical one with a closing slash kept as sent: the router serves
``/x`` and ``/x/`` by different routes. The prefix helper is SEGMENT-aware:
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

A stored or configured path is folded to that form; a request path the folding would change
is refused, because the router serves the path as sent.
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
    or a backslash, the raw target is not ASCII, or a request path holds a segment the
    canonical form would drop. The classifier treats it as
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
       letting a ``..`` walk above root (an escaping ``..`` normalizes to root). A ``.``
       that ends the path is kept: it names the whole of what a ``:path`` route holds.
    3. Re-encode each surviving segment reversibly (``%`` first, then ``/``).

    The result is an absolute, slash-collapsed path with no trailing slash (except root
    ``/``) and no dot segment but a final ``.``. Case is preserved — the API is mounted
    lowercase, so case-sensitivity is intentional.
    """
    segments: list[str] = []
    raw_segments = path.split("/")
    last = len(raw_segments) - 1
    for index, raw_segment in enumerate(raw_segments):
        decoded = unquote(raw_segment)
        for ch in decoded:
            code = ord(ch)
            if ch == "\\" or code < 0x20 or code == 0x7F:
                raise MalformedPathError(f"path {path!r} contains a NUL, control, or backslash byte")
        if decoded == "" or (decoded == "." and index != last):
            # "" is a duplicate/leading/trailing slash; "." is the current dir.
            continue
        if decoded == "..":
            if segments:
                segments.pop()
            # A ".." with nothing to pop escapes root — drop it (normalize to root).
            continue
        segments.append(decoded.replace("%", "%25").replace("/", "%2F"))
    return "/" + "/".join(segments)


def routed_path(path: str) -> str:
    """The canonical form of ``path`` with the closing slash the router reads kept: what routes are matched on.

    Idempotent, and raises as :func:`canonicalize_path` does.
    """
    canonical = canonicalize_path(path)
    return f"{canonical}/" if path.endswith("/") and canonical != "/" else canonical


def canonicalize_request_path(sent: str) -> str:
    """The canonical form of a request path ``sent``, refusing one the folding would change.

    The router serves the path as sent, so an empty segment, a ``..``, or a ``.`` before the
    end — plain or percent-encoded — raises :class:`MalformedPathError`: its folded form
    would name another route than the one served. One slash at the end is allowed.
    """
    canonical = canonicalize_path(sent)
    if canonical == "/":
        dropped = sent not in ("", "/")
    else:
        # Folding only ever drops segments, so an equal count means none was dropped.
        dropped = canonical.count("/") != f"/{sent.removeprefix('/')}".removesuffix("/").count("/")
    if dropped:
        raise MalformedPathError(f"request path {sent!r} holds an empty or dot segment")
    return canonical


def decoded_request_path(scope: Mapping[str, Any]) -> str:
    """The path an ordinary route matches: the once-decoded ``scope["path"]`` less any mounted ``root_path``.

    The prefix is removed as Starlette's ``get_route_path`` removes it.
    """
    path, root_path = scope["path"], scope.get("root_path", "")
    if root_path and under_prefix(path, root_path):
        return path[len(root_path) :]
    return path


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


def sent_path_params(scope: Mapping[str, Any], params: Mapping[str, str]) -> dict[str, str]:
    """The path parameters ``params`` matched in :func:`sent_request_path`, each percent-decoded once.

    Kept as they are when the ASGI server supplies no ``raw_path``: the path they were matched in
    is decoded already.
    """
    if scope.get("raw_path") is None:
        return dict(params)
    return {name: unquote(value) for name, value in params.items()}


def request_canonical_path(scope: Mapping[str, Any]) -> str:
    """The canonical form of the CURRENT request's path, refused where :func:`request_routed_path` refuses."""
    return canonicalize_path(request_routed_path(scope))


def request_routed_path(scope: Mapping[str, Any]) -> str:
    """The routed form of the CURRENT request's path, built from :func:`sent_request_path`.

    The raw target keeps a percent-encoded slash inside a segment (a state record ``{key}``)
    to ONE segment — the SAME form the raw-path router matches. A non-ASCII raw target, or
    one :func:`canonicalize_request_path` refuses, raises :class:`MalformedPathError`
    (fail-closed).
    """
    sent = sent_request_path(scope)
    if sent is None:
        raise MalformedPathError("raw request path is not ASCII")
    canonicalize_request_path(sent)
    return routed_path(sent)


def sent_path_is_canonical(scope: Mapping[str, Any]) -> bool:
    """Whether the request's path, as sent, is already the canonical form every access decision reads.

    Compares :func:`sent_request_path` with its canonical form. They may differ by one
    trailing slash at most; a ``..`` segment, a ``.`` before the end, an empty segment, or a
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


def strip_root_path(target: str, root_path: str) -> str:
    """The raw ``target`` with a mounted ``root_path`` prefix removed, the remainder kept as sent.

    ``root_path`` is a decoded literal and the router strips it from the decoded path, so the
    target's leading segments are compared with it decoded.
    """
    if not root_path:
        return target
    decoded, start = "", 0
    while start < len(target):
        end = target.find("/", start + 1)
        if end == -1:
            end = len(target)
        decoded += unquote(target[start:end])
        if decoded == root_path:
            return target[end:]
        if not root_path.startswith(decoded):
            return target
        start = end
    return target


def under_prefix(path: str, prefix: str) -> bool:
    """Whether ``path`` is ``prefix`` itself or a path-segment descendant of it.

    Equivalent to ``path == prefix or path.startswith(prefix + "/")``. Segment-aware,
    never a bare ``startswith`` (which would leak ``/apiary`` past a ``/api`` guard).
    """
    return path == prefix or path.startswith(f"{prefix}/")
