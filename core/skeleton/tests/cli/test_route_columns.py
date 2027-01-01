"""Drift + parity gate for the CLI's generated route->column table.

The ``tai42-cli`` package ships a generated ``commands._route_columns`` table so the
standalone client can render model-derived tables without importing the skeleton
registry it is banned from. This gate — which runs in the skeleton closure, where
BOTH packages are importable — keeps that table honest:

* **Drift** — re-derive the table from the live registry and assert the committed
  table matches it field-for-field, so a renamed/removed model field (or a new list
  route) reds here instead of silently mis-rendering.
* **Coverage** — every ``emit_records(..., route=(M, P))`` call resolves to a real
  table entry (no orphan route), and names a route the command actually ``@covers``.
* **No silent hand-fallback** — a command whose route HAS a derivable model derives
  from it, or passes the columns it prints as an explicit list whose every name is one
  of the derived columns, with the derived ``items_key``, so a renamed field or envelope
  key reds here. Any other hand-written ``columns=`` is allowed only where the route
  yields no single-list table (an opaque body, a multi-list envelope, a locally
  reshaped payload).
* **Tables printed with ``print_records``** — a command that shapes its rows itself prints
  without ``emit_records``; each field its columns show is one its route's rows send, a
  computed column standing for the fields ``_PRINTED_TABLES`` declares.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

import pytest

# Importing the app imports every command module (needed for the router universe
# ``load_api_routes`` enumerates, and it is the surface these calls live on).
import tai42_cli.app  # noqa: F401
from tai42_cli.commands import _common, _route_columns

_COMMANDS_DIR = Path(_common.__file__).parent
_GEN_PATH = Path(__file__).with_name("_gen_route_columns.py")


def _load_generator():
    spec = importlib.util.spec_from_file_location("_gen_route_columns", _GEN_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _as_plain(shapes) -> dict[tuple[str, str], tuple[str | None, tuple[str, ...]]]:
    # Compare by value across the two RouteShape NamedTuple classes (the committed
    # one and the generator's), independent of formatting or class identity.
    return {key: (shape.items_key, tuple(shape.columns)) for key, shape in shapes.items()}


def test_committed_table_matches_the_live_derivation() -> None:
    generator = _load_generator()
    derived = _as_plain(generator.derive_shapes())
    committed = _as_plain(_route_columns.ROUTE_TABLE_SHAPES)
    assert committed == derived, (
        "commands/_route_columns.py is stale — regenerate it with "
        "`python core/skeleton/tests/cli/_gen_route_columns.py` (then `ruff format`)."
    )


class _EmitCall:
    __slots__ = ("columns", "items_key", "route")

    def __init__(self, route: tuple[str, str] | None, columns: tuple[str, ...] | None, items_key: str | None) -> None:
        self.route = route
        #: The hand-written column names; ``None`` where the call derives them from its route.
        self.columns = columns
        #: The hand-written envelope key; ``None`` where the call passes none.
        self.items_key = items_key


def _route_tuple(node: ast.AST) -> tuple[str, str] | None:
    if (
        isinstance(node, ast.Tuple)
        and len(node.elts) == 2
        and all(isinstance(elt, ast.Constant) and isinstance(elt.value, str) for elt in node.elts)
    ):
        return (node.elts[0].value, node.elts[1].value)  # type: ignore[attr-defined]
    return None


def _literal_name(node: ast.expr) -> str:
    """The string a literal holds; any other expression stands as its source text."""
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ast.unparse(node)


def _column_names(node: ast.expr) -> tuple[str, ...]:
    """The names of a ``columns=`` argument."""
    elements = node.elts if isinstance(node, ast.List | ast.Tuple) else [node]
    return tuple(_literal_name(element) for element in elements)


def _covers_routes(func: ast.FunctionDef) -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    for decorator in func.decorator_list:
        if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Name) and decorator.func.id == "covers":
            for arg in decorator.args:
                pair = _route_tuple(arg)
                if pair is not None:
                    routes.add((pair[0].upper(), pair[1]))
    return routes


def _emit_calls(func: ast.FunctionDef) -> list[_EmitCall]:
    calls: list[_EmitCall] = []
    for node in ast.walk(func):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "emit_records"):
            continue
        keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
        route = None
        if "route" in keywords:
            route = _route_tuple(keywords["route"])
            assert route is not None, f"emit_records route= must be a literal (METHOD, PATH) tuple in {func.name}"
            route = (route[0].upper(), route[1])
        given = node.args[2] if len(node.args) >= 3 else keywords.get("columns")
        columns = _column_names(given) if given is not None and route is None else None
        key = keywords.get("items_key")
        calls.append(_EmitCall(route=route, columns=columns, items_key=_literal_name(key) if key is not None else None))
    return calls


def _renders_via_emit_result(func: ast.FunctionDef) -> bool:
    """Whether the command renders a response with ``emit_result`` (a whole object, not a
    table). A route it ``@covers`` and renders this way is legitimately not table-derived,
    so its derivable model does not make a sibling hand-written ``emit_records`` a
    silent fallback."""
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "emit_result"
        for node in ast.walk(func)
    )


def _command_functions(renderer: str = "emit_records") -> list[tuple[str, ast.FunctionDef]]:
    """Every function of the command modules that calls ``renderer``, labelled by its module and name."""
    functions: list[tuple[str, ast.FunctionDef]] = []
    for path in sorted(_COMMANDS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and any(
                isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == renderer
                for sub in ast.walk(node)
            ):
                functions.append((f"{path.name}::{node.name}", node))
    return functions


def test_derived_calls_resolve_to_a_real_table_entry() -> None:
    orphans: list[str] = []
    for label, func in _command_functions():
        for call in _emit_calls(func):
            if call.route is not None and call.route not in _route_columns.ROUTE_TABLE_SHAPES:
                orphans.append(f"{label}: route={call.route}")
    assert not orphans, f"emit_records route= with no generated table entry: {orphans}"


def test_derived_calls_name_a_covered_route() -> None:
    mismatched: list[str] = []
    for label, func in _command_functions():
        covers = _covers_routes(func)
        for call in _emit_calls(func):
            if call.route is not None and call.route not in covers:
                mismatched.append(f"{label}: route={call.route} not in @covers {sorted(covers)}")
    assert not mismatched, f"emit_records route= that the command does not @covers: {mismatched}"


def _hand_fallbacks(func: ast.FunctionDef, shapes: Mapping[tuple[str, str], _route_columns.RouteShape]) -> list[str]:
    """The hand-written ``emit_records`` column lists of ``func`` that mask a derivable model: the
    command covers a derivable route no ``route=`` call of it consumes, and no one such route's
    shape holds the list's columns under the call's ``items_key``."""
    # A command that also renders with emit_result covers a route it shows as a whole
    # object, not a table; that derivable route is not the one the hand-written
    # emit_records masks, so it must not count as an unconsumed model (fail-closed:
    # a command that ONLY table-renders still reds if it hand-writes a foreign column).
    if _renders_via_emit_result(func):
        return []
    calls = _emit_calls(func)
    derived_here = {call.route for call in calls if call.route is not None}
    unconsumed = {route for route in _covers_routes(func) if route in shapes} - derived_here
    if not unconsumed:
        return []
    return [
        f"hand-written columns {list(call.columns)} under items_key {call.items_key!r} "
        f"are not of the derived shape of {sorted(unconsumed)}"
        for call in calls
        if call.columns is not None
        and not any(
            call.items_key == shapes[route].items_key and set(call.columns) <= set(shapes[route].columns)
            for route in unconsumed
        )
    ]


def test_no_silent_hand_fallback_where_a_model_exists() -> None:
    offenders = [
        f"{label}: {fallback}"
        for label, func in _command_functions()
        for fallback in _hand_fallbacks(func, _route_columns.ROUTE_TABLE_SHAPES)
    ]
    assert not offenders, f"silent hand-fallback where a response model could derive the columns: {offenders}"


class _PrintedTable(NamedTuple):
    """Where the rows of a ``print_records`` table come from: the keys of the route's body that hold
    them, each a list of rows or one row (``root`` where the body is the list itself), none where the body is
    the one row, and the row fields each computed column is computed from."""

    row_keys: tuple[str, ...]
    computed: dict[str, tuple[str, ...]]


_CONVERSION_FIELDS: dict[str, tuple[str, ...]] = {
    "OWNER": ("owner",),
    "FROM": ("from_format",),
    "TO": ("to_format",),
    "TOOL": ("tool",),
    "FILE ARGUMENT": ("file_argument",),
    "DEFAULT": ("is_default",),
    "LOADED": ("loaded",),
}
_PLACE_FIELDS: dict[str, tuple[str, ...]] = {
    "KIND": ("kind",),
    "NAME": ("name",),
    "OWNER": ("owner",),
    "CONVERTS": ("conversions",),
}

_PRINTED_TABLES = {
    "agents.py::list_agents": _PrintedTable(("items",), {"active_version": ("version",)}),
    "fleet.py::list_workers": _PrintedTable(
        ("workers",),
        {
            "gen": ("generation",),
            "state": ("state", "stale"),
            "seen-since": ("beat_at",),
            "last-op": ("last_op",),
        },
    ),
    "mcp.py::list_mcp_advertised_tools": _PrintedTable(("tools",), {}),
    "media_formats.py::list_formats": _PrintedTable(
        ("items",), {"FORMAT": ("format",), "LABEL": ("label",), "KIND": ("kind",)}
    ),
    "media_formats.py::list_conversions": _PrintedTable(("items",), _CONVERSION_FIELDS),
    "media_formats.py::declare_conversion": _PrintedTable((), _CONVERSION_FIELDS),
    "media_formats.py::set_default_conversion": _PrintedTable((), _CONVERSION_FIELDS),
    "media_formats.py::list_places": _PrintedTable(("items",), _PLACE_FIELDS),
    "media_formats.py::set_place": _PrintedTable((), _PLACE_FIELDS),
    "publications.py::list_versions": _PrintedTable(("root",), {"source": ("body",)}),
    "publications.py::show_app": _PrintedTable(("live", "test"), {"lane": ()}),
    "session.py::list_sessions": _PrintedTable(("items",), {"origin_key": ("origin",)}),
}


def _printing_commands() -> dict[str, ast.FunctionDef]:
    """The commands that call ``print_records`` themselves, not through ``emit_records``."""
    functions = dict(_command_functions("print_records"))
    del functions["_common.py::emit_records"]
    return functions


def _printed_columns(label: str, func: ast.FunctionDef) -> tuple[str, ...]:
    """The columns of the one ``print_records`` call of ``func``: a literal, or a name of ``func`` or of its module."""
    (columns,) = [
        node.args[1]
        for node in ast.walk(func)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print_records"
    ]
    if isinstance(columns, ast.Name):
        for node in ast.walk(func):
            if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == columns.id:
                return _column_names(node.value)
        module = importlib.import_module(f"tai42_cli.commands.{label.partition('.py::')[0]}")
        return tuple(getattr(module, columns.id))
    return _column_names(columns)


def test_every_command_that_calls_print_records_declares_its_table() -> None:
    assert _printing_commands().keys() == _PRINTED_TABLES.keys()


@pytest.mark.parametrize("label", _PRINTED_TABLES)
def test_every_column_of_a_printed_table_is_a_field_its_route_sends(label: str) -> None:
    func, table = _printing_commands()[label], _PRINTED_TABLES[label]
    gen = _load_generator()
    shown = {field for column in _printed_columns(label, func) for field in table.computed.get(column, (column,))}
    routes = _covers_routes(func)
    assert routes, f"{label} covers no route"
    for method, path in sorted(routes):
        (model,) = [m.response_model for m in gen.load_api_routes() if m.path == path and method in m.methods]
        body = gen._body_fields(model)
        rows = [gen._list_element(body[key].annotation) or body[key].annotation for key in table.row_keys]
        sent = {field for row in rows for field in gen._row_columns(row)} if rows else set(body)
        assert shown <= sent, f"{label} shows fields {method} {path} does not send: {sorted(shown - sent)}"


@pytest.mark.parametrize(
    ("call", "refused"),
    [
        ('emit_records(ctx, data, route=("GET", "/api/widgets"))', False),
        ('emit_records(ctx, data, ["id", "label"], items_key="items")', False),
        ('emit_records(ctx, data, columns=("label",), items_key="items")', False),
        ('emit_records(ctx, data, ["id", "title"], items_key="items")', True),
        ('emit_records(ctx, data, columns=["title"], items_key="items")', True),
        ('emit_records(ctx, data, COLUMNS, items_key="items")', True),
        ('emit_records(ctx, data, ["id", "label"], items_key="rows")', True),
        ('emit_records(ctx, data, ["id", "label"], items_key=ITEMS_KEY)', True),
        ('emit_records(ctx, data, ["id", "label"])', True),
    ],
)
def test_a_hand_written_list_on_a_derivable_route_keeps_to_its_derived_shape(call: str, refused: bool) -> None:
    shapes = {
        ("GET", "/api/widgets"): _route_columns.RouteShape(items_key="items", columns=("id", "label", "created_at"))
    }
    func = ast.parse(f'@covers(("GET", "/api/widgets"))\ndef widgets(ctx):\n    {call}\n').body[0]
    assert isinstance(func, ast.FunctionDef)
    assert bool(_hand_fallbacks(func, shapes)) is refused
    assert not _hand_fallbacks(func, {})


def test_a_union_of_row_models_sharing_one_field_list_renders_those_fields() -> None:
    from typing import Annotated, Literal

    from pydantic import BaseModel, Field

    gen = _load_generator()

    class _First(BaseModel):
        kind: Literal["first"]
        name: str

    class _Second(BaseModel):
        kind: Literal["second"]
        name: str

    class _Other(BaseModel):
        label: str

    shared = Annotated[_First | _Second, Field(discriminator="kind")]

    class _Shared(BaseModel):
        items: list[shared]  # type: ignore[valid-type]

    class _Mixed(BaseModel):
        items: list[_First | _Other]

    assert gen._shape_of(_Shared) == gen.RouteShape(items_key="items", columns=("kind", "name"))
    assert gen._shape_of(_Mixed) is None


def test_a_field_excluded_from_the_response_body_is_no_column() -> None:
    from pydantic import BaseModel, Field

    gen = _load_generator()

    class _Row(BaseModel):
        name: str
        bookkeeping: str | None = Field(default=None, exclude=True)

    class _Rows(BaseModel):
        items: list[_Row]

    class _Summary(BaseModel):
        ids: list[str]
        label: str
        bookkeeping: str | None = Field(default=None, exclude=True)

    class _Envelope(BaseModel):
        ids: list[str]
        stray: list[str] = Field(default_factory=list, exclude=True)

    assert gen._shape_of(_Rows) == gen.RouteShape(items_key="items", columns=("name",))
    assert gen._shape_of(_Summary) == gen.RouteShape(items_key=None, columns=("ids", "label"))
    assert gen._shape_of(_Envelope) == gen.RouteShape(items_key="ids", columns=("value",))


def test_a_column_is_the_key_the_response_body_serializes_the_field_under() -> None:
    from pydantic import BaseModel, ConfigDict, Field
    from pydantic.alias_generators import to_camel

    gen = _load_generator()

    class _Row(BaseModel):
        schema_: str = Field(alias="schema")
        label: str = Field(serialization_alias="title")
        plain: str

    class _Rows(BaseModel):
        model_config = ConfigDict(alias_generator=to_camel)

        row_items: list[_Row]

    class _Summary(BaseModel):
        ids_: list[str] = Field(alias="ids")
        label: str = Field(serialization_alias="title")

    assert gen._shape_of(_Rows) == gen.RouteShape(items_key="rowItems", columns=("schema", "title", "plain"))
    assert gen._shape_of(_Summary) == gen.RouteShape(items_key=None, columns=("ids", "title"))
