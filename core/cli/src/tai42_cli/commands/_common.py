"""Shared helpers for the remote command groups.

Every ``tai`` remote command is a thin wrapper over one or more of the server's
``/api/*`` routes — it resolves a configured :class:`ApiClient` from the invocation
context, calls the route, and renders the result (or lets the typed error surface
loudly). This module holds the small pieces every group reuses:

* :func:`app_context` — recover the :class:`AppContext` the root callback stashed
  on the Typer context;
* :func:`covers` — record the ``/api/*`` route(s) a command invokes, so the
  CLI↔route parity gate can prove every registered route has a command;
* argument parsers for the JSON / ``key=value`` inputs the write commands accept;
* the record/result/stream rendering helpers that honor the global ``--json``.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, NoReturn
from urllib.parse import quote

import typer
from tai42_contract.manifest import ExtensionElement, normalize_extension_combo

from tai42_cli.client import ApiClient
from tai42_cli.commands._route_columns import ROUTE_TABLE_SHAPES
from tai42_cli.context import AppContext
from tai42_cli.render import one_line, print_json, print_records, print_result, strip_control, write_exact, write_text

# The set of ``(method, path)`` routes every imported remote command declares it
# invokes. The parity gate reads this after importing the command modules and
# asserts every registered ``/api/*`` route (minus its allowlist) appears here.
COVERED_ROUTES: set[tuple[str, str]] = set()


def covers(*routes: tuple[str, str]):
    """Record the ``(method, path)`` route(s) a command invokes for the parity gate.

    Each entry is ``("GET", "/api/tools")``-shaped, matching the registry's own
    ``path`` and one of its ``methods``. A command that fans out to more than one
    route (a list plus its download variant, say) declares them all.
    """

    def decorator(func):
        for method, path in routes:
            COVERED_ROUTES.add((method.upper(), path))
        return func

    return decorator


def compact(pairs: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``pairs`` with every ``None``-valued entry dropped.

    The single home for the "assemble a query/body from optional inputs" pattern:
    a caller maps each optional flag to its value (or ``None`` when unset) and this
    keeps only the ones that carry a value, so an omitted flag never reaches the
    wire as an empty parameter.
    """
    return {key: value for key, value in pairs.items() if value is not None}


# The path segments the HTTP transport removes from an address before it sends it.
_TRANSPORT_REMOVED_SEGMENTS = (".", "..")


def seg(value: Any) -> str:
    """A user-supplied value percent-encoded as ONE path segment (``safe=""`` encodes ``/`` too).

    A value that carries a reserved character — a state record ``key`` legitimately holds
    ``/``, a name a space or ``#`` — forms a single valid segment the server routes to intact
    rather than splitting or truncating. A value with no reserved character is unchanged. Every
    ``/api/...`` path built by interpolating user input into a single-segment ``{name}``
    parameter wraps it in this.

    The HTTP transport removes a ``.`` or ``..`` segment from a request path, so such a value
    would address another route: it is refused here, before any request.
    """
    text = str(value)
    if text in _TRANSPORT_REMOVED_SEGMENTS:
        raise typer.BadParameter(
            f"{text!r} cannot be sent as a name: a '.' or '..' segment is removed from the request's address"
        )
    return quote(text, safe="")


def subpath(value: Any) -> str:
    """A user-supplied store key bound to a ``{name:path}`` route parameter — a multi-segment path.

    Each segment is percent-encoded while ``safe="/"`` keeps the ``/`` separators, so a
    reserved character inside a segment forms a valid segment and the path structure the
    ``:path`` converter matches on survives on the wire. Contrast :func:`seg`, which encodes a
    value as ONE segment (``/`` included) for a single-segment ``{name}`` parameter.

    The HTTP transport removes ``.`` and ``..`` segments from a request path, so a key with one
    would silently reach another key: it is refused here, before any request, in the server's
    words. Every other spelling is sent as typed. A key with an empty segment (``a//b``, ``/a``)
    is refused by the access-control guard with its ``403`` for a signed-in caller, by the store
    with its ``400`` where access control is off; one with a slash at its end (``x/``) by the
    store with its ``400``.
    """
    text = str(value)
    if any(segment in _TRANSPORT_REMOVED_SEGMENTS for segment in text.split("/")):
        raise typer.BadParameter(
            f"non-canonical store key {text!r}: a key is '/'-separated names with no empty, '.' or '..' segment"
        )
    return quote(text, safe="/")


def app_context(ctx: typer.Context) -> AppContext:
    """The :class:`AppContext` the root callback placed on the Typer context."""
    obj = ctx.obj
    if not isinstance(obj, AppContext):
        raise RuntimeError("CLI invocation context is not initialized")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
    return obj


def parse_json_object(value: str, *, param_hint: str) -> dict[str, Any]:
    """Parse ``value`` as a JSON object, raising a usage error otherwise."""
    parsed = parse_json_value(value, param_hint=param_hint)
    if not isinstance(parsed, dict):
        raise typer.BadParameter("must be a JSON object", param_hint=param_hint)
    return parsed


def _refuse_constant(word: str) -> NoReturn:
    raise ValueError(f"{word} is not JSON")


def _load_json(text: str) -> Any:
    """Parse ``text`` as JSON, raising ``ValueError`` otherwise; ``NaN`` and ``Infinity`` are no JSON."""
    return json.loads(text, parse_constant=_refuse_constant)


def parse_json_value(value: str, *, param_hint: str) -> Any:
    """Parse ``value`` as any JSON value, raising a usage error otherwise."""
    try:
        return _load_json(value)
    except ValueError as exc:
        raise typer.BadParameter(f"must be valid JSON: {exc}", param_hint=param_hint) from exc


def parse_json_value_or_file(value: str, *, param_hint: str) -> Any:
    """Parse ``value`` as any JSON value, or the file ``@<path>`` names; a usage error otherwise."""
    if value.startswith("@"):
        return parse_json_value(read_text_file(value[1:], param_hint=param_hint), param_hint=param_hint)
    return parse_json_value(value, param_hint=param_hint)


def parse_extension_combo(value: str, *, param_hint: str) -> list[ExtensionElement]:
    """Parse ONE extension combo as the contract reads it, raising a usage error naming its refusal.

    A combo authored on the CLI is the ``ExtensionElement`` list the ``/api/tools/{name}/extensions``
    and ``/api/presets`` doors accept, so it round-trips losslessly to the wire.
    """
    return _normalized_combo(parse_json_value(value, param_hint=param_hint), param_hint=param_hint)


def parse_extension_combos(value: str, *, param_hint: str) -> list[list[ExtensionElement]]:
    """Parse a full extension spec — a JSON array of combos, each as the contract reads it.

    An empty top-level array is legal (it clears the tool's/preset's extensions).
    """
    parsed = parse_json_value(value, param_hint=param_hint)
    if not isinstance(parsed, list):
        raise typer.BadParameter("must be a JSON array of extension combos", param_hint=param_hint)
    return [_normalized_combo(combo, param_hint=param_hint) for combo in parsed]


def _normalized_combo(combo: object, *, param_hint: str) -> list[ExtensionElement]:
    try:
        return normalize_extension_combo(combo)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint=param_hint) from exc


def _apply_kw_pairs(result: dict[str, Any], kw: Sequence[str] | None, *, param_hint: str) -> None:
    """Merge repeated ``key=value`` pairs into ``result`` in place.

    Each value is parsed as JSON and falls back to the literal string. A pair overrides the
    same key already present. A token without ``=`` or with an empty key raises a usage error.
    """
    for pair in kw or []:
        key, sep, raw = pair.partition("=")
        if not sep or not key:
            raise typer.BadParameter(f"expected key=value, got {pair!r}", param_hint=param_hint)
        try:
            result[key] = _load_json(raw)
        except ValueError:
            result[key] = raw


def parse_kwargs(kwargs_json: str | None, kw: Sequence[str] | None) -> dict[str, Any]:
    """Build a kwargs mapping from an optional ``--kwargs`` JSON object plus repeated ``--kw`` pairs.

    Each ``--kw key=value`` value is parsed as JSON, falling back to the literal string. A
    ``--kw`` pair overrides the same key from ``--kwargs``.
    """
    result: dict[str, Any] = {}
    if kwargs_json is not None:
        result.update(parse_json_object(kwargs_json, param_hint="--kwargs"))
    _apply_kw_pairs(result, kw, param_hint="--kw")
    return result


def load_kwargs_arg(
    inline: str | None,
    file: str | None,
    kw: Sequence[str] | None,
    *,
    param_hint: str,
    file_param_hint: str,
    kw_param_hint: str,
) -> dict[str, Any]:
    """Build a kwargs mapping from an inline JSON object or a file/stdin (``-``) source plus ``key=value`` pairs.

    The object source keeps a secret off the command line (a value on argv leaks via
    ``ps`` and shell history). Giving both the inline and file source is a usage error;
    a ``key=value`` pair overrides the same key from the object source.
    """
    base = load_json_object_arg(inline, file, param_hint=param_hint, file_param_hint=file_param_hint)
    result: dict[str, Any] = dict(base) if base is not None else {}
    _apply_kw_pairs(result, kw, param_hint=kw_param_hint)
    return result


def _split_assignment(text: str) -> tuple[str, str] | None:
    """Split ``KEY=VALUE`` on the FIRST ``=`` — key stripped, value verbatim.

    Returns ``None`` when there is no ``=`` or the key is empty.
    """
    key, sep, value = text.partition("=")
    key = key.strip()
    if not sep or not key:
        return None
    return key, value


def parse_assignment_arg(token: str, *, param_hint: str, form: str = "KEY=VALUE") -> tuple[str, str]:
    """One ``KEY=VALUE`` command-line token, raising a usage error naming ``form`` otherwise."""
    pair = _split_assignment(token)
    if pair is None:
        raise typer.BadParameter(f"expected {form}, got {token!r}", param_hint=param_hint)
    return pair


def parse_env_lines(text: str, *, source: str) -> list[tuple[str, str]]:
    """Parse ``KEY=VALUE`` lines from ``text`` (see :func:`_split_assignment`).

    Blank lines and lines whose first non-space character is ``#`` are skipped; any
    other line that is not ``KEY=VALUE`` raises a usage error naming ``source`` and
    the 1-based line number ONLY — never the line content, which may itself be a
    secret. No quote processing — the value is taken verbatim.
    """
    pairs: list[tuple[str, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        pair = _split_assignment(line)
        if pair is None:
            raise typer.BadParameter(f"{source} line {line_number}: expected KEY=VALUE with a non-empty key")
        pairs.append(pair)
    return pairs


def merge_assignments(target: dict[str, str], pairs: Iterable[tuple[str, str]], *, source: str) -> None:
    """Merge ``(key, value)`` pairs into ``target``, raising a usage error on any duplicate key.

    A key already present names a usage error — there is no silent last-wins precedence across
    or within sources.
    """
    for key, value in pairs:
        if key in target:
            raise typer.BadParameter(f"key {key!r} was given more than once (via {source})")
        target[key] = value


def _not_utf8(source: str, exc: UnicodeDecodeError, *, param_hint: str) -> typer.BadParameter:
    return typer.BadParameter(f"cannot read {source}: not UTF-8 text ({exc})", param_hint=param_hint)


def read_stdin_text(*, param_hint: str) -> str:
    """The whole of stdin decoded as UTF-8, the encoding of every file a command reads.

    Bytes that are not UTF-8 raise a usage error naming the option.
    """
    try:
        return sys.stdin.buffer.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _not_utf8("stdin", exc, param_hint=param_hint) from exc


def unreadable_path(path: str | Path, exc: OSError, *, param_hint: str) -> typer.BadParameter:
    """The usage error of a local path the command cannot read, naming the option and the error's own cause."""
    return typer.BadParameter(f"cannot read {str(path)!r}: {exc}", param_hint=param_hint)


def local_failure(exc: Exception) -> typer.Exit:
    """Print what failed on this machine, in the error's own words, and give the command's exit."""
    write_text(f"Error: {exc}", err=True)
    return typer.Exit(1)


def read_text_file(path: str | Path, *, param_hint: str) -> str:
    """The whole text of the file at ``path``, decoded as UTF-8, its line breaks as they are.

    A missing, unreadable or non-UTF-8 file raises a usage error naming the option.
    """
    try:
        return Path(path).read_text(encoding="utf-8", newline="")
    except OSError as exc:
        raise unreadable_path(path, exc, param_hint=param_hint) from exc
    except UnicodeDecodeError as exc:
        raise _not_utf8(repr(str(path)), exc, param_hint=param_hint) from exc


def read_bytes_file(path: str | Path, *, param_hint: str) -> bytes:
    """The whole content of the file at ``path``; a file that cannot be read raises a usage error naming the option."""
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise unreadable_path(path, exc, param_hint=param_hint) from exc


def upload_media(client: ApiClient, file: tuple[str, bytes]) -> str:
    """Upload one ``(name, content)`` file through ``POST /api/media`` and return the media id it minted."""
    return client.request_raw("POST", "/api/media", files=[("file", file)]).json()["data"]["media_id"]


def read_migration(path: Path) -> dict[str, str]:
    """The ``migration`` object of a request: the jq program in the ``--migration`` file at ``path``."""
    return {"program": read_text_file(path, param_hint="--migration")}


def read_json_document(data: str | None, file: Path | None) -> Any:
    """Read a JSON document from ``--data``, a ``--file`` path, or stdin (in that order).

    A document must be supplied through exactly one source.
    """
    if data is not None and file is not None:
        raise typer.BadParameter("pass the document through only one of --data / --file")
    if data is not None:
        return parse_json_value(data, param_hint="--data")
    if file is not None:
        return parse_json_value(read_text_file(file, param_hint="--file"), param_hint="--file")
    text = read_stdin_text(param_hint="stdin")
    if not text.strip():
        raise typer.BadParameter("no document on stdin (pass --data, --file, or pipe JSON)")
    return parse_json_value(text, param_hint="stdin")


def read_file_or_stdin(source: str, *, param_hint: str) -> str:
    """Read the whole text of ``source``, or of stdin when ``source`` is ``-``.

    Keeps a secret value off the command line (a value on argv leaks via ``ps`` and
    shell history). A missing, unreadable or non-UTF-8 input raises a usage error naming the option.
    """
    if source == "-":
        return read_stdin_text(param_hint=param_hint)
    return read_text_file(source, param_hint=param_hint)


def load_json_object_arg(
    inline: str | None,
    file: str | None,
    *,
    param_hint: str,
    file_param_hint: str,
) -> dict[str, Any] | None:
    """Resolve a JSON object from an inline string OR a file/stdin (``-``) source.

    Reading the value from a file keeps a secret off the command line (a value on
    argv leaks via ``ps`` and shell history). Giving both is a usage error; giving
    neither returns ``None``.
    """
    if inline is not None and file is not None:
        raise typer.BadParameter(f"give only one of {param_hint} or {file_param_hint}", param_hint=file_param_hint)
    if inline is not None:
        return parse_json_object(inline, param_hint=param_hint)
    if file is not None:
        return parse_json_object(read_file_or_stdin(file, param_hint=file_param_hint), param_hint=file_param_hint)
    return None


def refuse_value_with_its_clear(option: str, *, given: bool, cleared: bool) -> None:
    """Refuse ``option`` given together with its ``--clear-*`` twin: setting and removing a field at once."""
    if given and cleared:
        raise typer.BadParameter(f"pass either {option} or --clear-{option.removeprefix('--')}, not both")


def unset_options(
    body: Mapping[str, Any], names: Iterable[str], options: Mapping[str, tuple[str, Any]]
) -> dict[str, Any]:
    """The body keys the ``--unset`` ``names`` clear, each as sent; an option given beside its own unset is refused.

    ``options`` maps each name to its body key and the value that clears it.
    """
    cleared: dict[str, Any] = {}
    for name in names:
        key, empty = options[name]
        if key in body:
            raise typer.BadParameter(f"pass either --{name} or --unset {name}, not both")
        cleared[key] = empty
    return cleared


def load_text_arg(
    inline: str | None,
    file: str | None,
    *,
    param_hint: str,
    file_param_hint: str,
) -> str | None:
    """Resolve a text value, as written, from an inline string OR a file/stdin (``-``) source.

    Giving both is a usage error; giving neither returns ``None``.
    """
    if inline is not None and file is not None:
        raise typer.BadParameter(f"give only one of {param_hint} or {file_param_hint}", param_hint=file_param_hint)
    if inline is not None:
        return inline
    if file is not None:
        return read_file_or_stdin(file, param_hint=file_param_hint)
    return None


def read_secret_arg(
    inline: str | None,
    file: str | None,
    *,
    param_hint: str,
    file_param_hint: str,
) -> str | None:
    """Resolve a plain secret string from an inline value OR a file/stdin (``-``) source.

    Reading the value from a file keeps a secret off the command line (a value on
    argv leaks via ``ps`` and shell history); a ``-`` path reads it from stdin,
    stripped. Giving both sources is a usage error; giving neither returns ``None``.
    """
    if inline is not None and file is not None:
        raise typer.BadParameter(f"give only one of {param_hint} or {file_param_hint}", param_hint=file_param_hint)
    if inline is not None:
        return inline
    if file is not None:
        return read_file_or_stdin(file, param_hint=file_param_hint).strip()
    return None


def reject_double_stdin(*sources: str | None, param_hint: str) -> None:
    """Reject more than one option value that reads stdin (``-``) — stdin drains on the first read.

    Two values each set to ``-`` would each try to consume stdin, but the first read drains
    it, so the second would see nothing; naming both is a usage error rather than a silent
    empty value.
    """
    if sources.count("-") > 1:
        raise typer.BadParameter("only one option may read from stdin ('-')", param_hint=param_hint)


#: The ``--cursor`` option of every paged list command: where the page it prints starts.
PageCursor = Annotated[str | None, typer.Option("--cursor", help="The next_cursor of a prior page.")]


def print_next_page(data: Any) -> None:
    """Print what the answered page leaves unread.

    A line saying more matches may exist when the page's search stopped early, then the flag
    that reads the next page when the page names one.
    """
    if not isinstance(data, Mapping) or "next_cursor" not in data:
        return
    if data.get("truncated"):
        write_text("The search stopped early: more matches may exist.")
    next_cursor = data["next_cursor"]
    if next_cursor is not None:
        write_text(f"Next page: --cursor {one_line(str(next_cursor))}")


def emit_records(
    ctx_obj: AppContext,
    data: Any,
    columns: Sequence[str] | None = None,
    *,
    items_key: str | None = None,
    route: tuple[str, str] | None = None,
) -> None:
    """Render a list result as a table, or the raw payload under ``--json``.

    The table ``columns`` and the envelope ``items_key`` are DERIVED from the route's
    declared response model: pass ``route=(METHOD, PATH)`` (the command's ``@covers``
    route) and the shape is read from the generated :data:`ROUTE_TABLE_SHAPES`. A
    command passes ``columns`` (and any ``items_key``) explicitly instead where the full
    row is too wide for a terminal, each name one of the route's derived columns and
    ``items_key`` the route's derived one, or where the route has no single-list model
    to tabulate — a bare/opaque body, a multi-list envelope, or a locally reshaped
    payload; the two forms are mutually exclusive.

    ``items_key`` pulls the row list out of an ``{items, total}``-style envelope for
    the table while the ``--json`` form still emits the whole payload. A row that is
    a bare scalar (a list of names) is wrapped under the first column. An envelope whose
    ``next_cursor`` is set prints, after the table, the flag that reads the next page; one whose
    search stopped early says so.
    """
    if route is not None:
        if columns is not None or items_key is not None:
            raise ValueError(
                f"emit_records for {route} was given both a route (derived shape) and an explicit "
                "columns/items_key — pass one or the other, never both"
            )
        shape = ROUTE_TABLE_SHAPES.get(route)
        if shape is None:
            raise KeyError(
                f"emit_records route {route} has no derived shape: its response model yields no "
                "single-list table. Pass explicit columns, or fix the @covers route."
            )
        columns, items_key = shape.columns, shape.items_key
    elif columns is None:
        raise ValueError("emit_records needs a route (derived shape) or an explicit columns list")
    if ctx_obj.json_output:
        print_json(data)
        return
    rows: Any = data.get(items_key, []) if items_key is not None and isinstance(data, Mapping) else data
    normalized = [row if isinstance(row, Mapping) else {columns[0]: row} for row in rows]
    print_records(normalized, columns, json_output=False)
    print_next_page(data)


def emit_result(ctx_obj: AppContext, data: Any) -> None:
    """Render a single result, honoring ``--json``; a page that names a next page ends with its flag."""
    print_result(data, json_output=ctx_obj.json_output)
    if not ctx_obj.json_output:
        print_next_page(data)


def emit_result_then_notes(ctx_obj: AppContext, data: Mapping[str, Any]) -> None:
    """Render a result that carries ``notes``, honoring ``--json``: its table, then each note on its own line."""
    if ctx_obj.json_output:
        emit_result(ctx_obj, data)
        return
    emit_result(ctx_obj, {key: value for key, value in data.items() if key != "notes"})
    for note in data.get("notes", ()):
        write_text(note)


def stream_frames(
    ctx_obj: AppContext,
    method: str,
    path: str,
    *,
    json_body: Any | None = None,
    params: Mapping[str, Any] | None = None,
) -> None:
    """Stream an SSE route to stdout, one :func:`print_frame` line per frame as it arrives, never buffered whole."""
    with ctx_obj.client() as client:
        for event, data, frame_id in client.stream(method, path, json=json_body, params=params):
            print_frame(event, data, frame_id)


def print_frame(event: str | None, data: str, frame_id: str | None) -> None:
    """Print one SSE frame as its JSON line, flushed at once."""
    write_text(_render_frame(event, data, frame_id))


def _render_frame(event: str | None, data: str, frame_id: str | None) -> str:
    """Render one SSE frame as the line ``{"id": <id>, "event": <type>, "data": <payload>}``.

    ``id`` is left out where the frame has none. The payload is parsed as JSON, as the
    routes send it; one that is not JSON is carried as a string of its raw text.
    """
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        payload = data
    cursor = {} if frame_id is None else {"id": frame_id}
    return json.dumps({**cursor, "event": event, "data": payload})


def print_download(
    ctx_obj: AppContext,
    method: str,
    path: str,
    *,
    json_body: Any | None = None,
    params: Mapping[str, Any] | None = None,
) -> bytes:
    """Write the body of a DOWNLOAD route to stdout byte for byte, and return it.

    A few routes answer a file download — a stored object, a bare backup document or
    a CSV/JSON export — outside the ``{"data": ...}`` envelope the enveloped client helpers
    unwrap. The client's :meth:`ApiClient.request_raw` performs the auth'd request
    and applies the typed-error mapping without unwrapping an envelope, so error
    handling stays owned by the one client module.
    """
    with ctx_obj.client() as client:
        body = client.request_raw(method, path, json=json_body, params=params).content
    write_exact(body)
    return body


def ask(question: str) -> None:
    """Ask ``question`` on stderr; anything but a yes aborts the command."""
    typer.confirm(strip_control(one_line(question)), abort=True, err=True)


def echo_stderr(message: str) -> None:
    """Write an informational line to stderr, keeping stdout clean for data."""
    write_text(message, err=True)
