"""The places that convert files, over neutral kinds: which are listed, their lines, and who may set them."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, ClassVar, Literal

import pytest
from pydantic import BaseModel
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.errors import CompletionOwedError, OperationError
from tai42_contract.media_formats import ConversionLine, ConversionPlace
from tai42_contract.ownership import (
    KindNoun,
    OwnedKind,
    OwnedRecord,
    OwnerEndedError,
    OwnershipAct,
    OwnershipLevel,
    RecordOutOfReachError,
)
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.role_surface import EDITOR_JQ, VIEWER_JQ
from tai42_skeleton.access_control.roles import StoredRole
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.media_formats import places
from tai42_skeleton.media_formats.places import (
    ConversionPlaceKind,
    ConversionPlaceRecord,
    register_conversion_place_kind,
)
from tai42_skeleton.operations import media_formats as ops
from tai42_skeleton.operations.decorator import operation, operation_metadata_of
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    PermissionDeniedError,
)
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.ownership.check import check_act, records_in_reach
from tai42_skeleton.routers import media_formats as router

from .._deployment_settings import turn_default_database_on
from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.media_conversion_lists import CSV, PDF, TEXT, ConversionLists, conversion_lists
from .._fakes.ownership_check import every_role_reads_every_feature
from .._http_requests import json_request
from .._http_responses import response_json
from .._route_generations import ProbeRoute, commit_generation
from ..access_control.conftest import FakeAccessControlPg, pg, redis, role_holders, seeded_role_store

__all__ = ["conversion_lists", "pg", "redis", "role_holders", "seeded_role_store"]

_LINE = ConversionLine(from_format=PDF, to_format=TEXT)
_CSV_LINE = ConversionLine(from_format=CSV, to_format=TEXT)
_TWICE = [_LINE, ConversionLine(from_format=PDF, to_format="image/png")]


def _kind_of(key: str) -> OwnedKind:
    noun = KindNoun(one=key.removesuffix("s"), many=key)
    return OwnedKind(level=OwnershipLevel.TEAM, key=key, feature=key, noun=noun)


class _OwnedWidget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = _kind_of("widgets")


class _Widget(BaseModel):
    """One stored record of the neutral kind."""

    ownership: OwnedRecord
    conversions: list[ConversionLine] = []
    target: str | None = None


class _Widgets:
    """The kind ``widgets``: its records, the lines each write was handed, and its two operations' routes."""

    def __init__(self, key: str = "widgets") -> None:
        self.key = key
        self.held: dict[str, _Widget] = {}
        self.written: list[tuple[str, list[ConversionLine]]] = []
        self.write_refusal: OperationError | None = None

    def hold(self, name: str, *lines: ConversionLine, target: str | None = None, **ownership: Any) -> None:
        record = _OwnedWidget(**{"owner": "alice", **ownership})
        self.held[name] = _Widget(ownership=record, conversions=list(lines), target=target)

    def _record(self, name: str) -> ConversionPlaceRecord:
        held = self.held[name]
        return ConversionPlaceRecord(
            name=name, ownership=held.ownership, conversions=held.conversions, target=held.target
        )

    async def list_in_reach(self) -> list[ConversionPlaceRecord]:
        reached = await records_in_reach([(name, held.ownership) for name, held in self.held.items()])
        return [self._record(name) for name, _ in reached]

    async def write_lines(self, name: str, lines: Sequence[ConversionLine]) -> ConversionPlaceRecord:
        if name not in self.held:
            raise RecordOutOfReachError(self.owned_kind, name)
        await check_act(self.held[name].ownership, OwnershipAct.EDIT, name=name)
        if self.write_refusal is not None:
            raise self.write_refusal
        self.written.append((name, list(lines)))
        self.held[name].conversions = list(lines)
        return self._record(name)

    @property
    def owned_kind(self) -> OwnedKind:
        return _kind_of(self.key)

    def routes(self) -> tuple[ProbeRoute, ProbeRoute]:
        return (
            ProbeRoute(f"/api/{self.key}", tags=(self.key,)),
            ProbeRoute(f"/api/{self.key}/{{widget_name}}", methods=("POST",), tags=(self.key,), action="write"),
        )

    def register(self) -> None:
        registry = OperationRegistry()

        @operation(name=f"list_{self.key}", summary="List", tags=[self.key], registry=registry)
        async def list_widgets() -> dict[str, object]:
            raise AssertionError("the places run no operation of a kind")

        @operation(name=f"save_{self.key}", summary="Save", tags=[self.key], registry=registry)
        async def save_widget(widget_name: str) -> dict[str, object]:
            raise AssertionError("the places run no operation of a kind")

        for asked, route in zip((list_widgets, save_widget), self.routes(), strict=True):
            metadata = operation_metadata_of(asked)
            metadata.route_template, metadata.http_method = route.path, route.methods[0]
        register_conversion_place_kind(
            ConversionPlaceKind(
                kind=self.owned_kind,
                list_operation=list_widgets,
                save_operation=save_widget,
                save_name_argument="widget_name",
                list_in_reach=self.list_in_reach,
                write_lines=self.write_lines,
            )
        )


class _Admission:
    """What the check of a kind's operations was asked, and what it denies."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, object]]] = []
        self.denied: set[str] = set()

    async def check(self, _caller: object, asked: Any, arguments: dict[str, object]) -> None:
        self.asked.append((asked.name, arguments))
        if self.denied & {asked.name, *map(str, arguments.values())}:
            raise PermissionDeniedError("access denied")


@pytest.fixture(autouse=True)
def _kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(places, "_KINDS", {})


@pytest.fixture
def widgets(monkeypatch: pytest.MonkeyPatch, conversion_lists: ConversionLists, pg: FakeAccessControlPg) -> _Widgets:
    """The kind registered, the tools ``acme_ocr`` and ``acme_reader`` loaded.

    Access control is on, and no principal has a record.
    """
    set_access_control(monkeypatch, enable=True)
    turn_default_database_on(monkeypatch)
    kind = _Widgets()
    kind.register()

    async def has_tool(name: str) -> bool:
        return name in {"acme_ocr", "acme_reader"}

    app = SimpleNamespace(tools=SimpleNamespace(has_tool=has_tool))
    monkeypatch.setattr(ops, "instance", SimpleNamespace(app=app))
    every_role_reads_every_feature(monkeypatch)
    return kind


@pytest.fixture
def admission(monkeypatch: pytest.MonkeyPatch) -> _Admission:
    """Every operation of a kind admitted but the denied ones."""
    admission = _Admission()
    monkeypatch.setattr(ops, "check", admission.check)
    return admission


async def _places() -> dict[str, ConversionPlace]:
    return {place.name: place for place in (await ops.list_conversion_places()).items}


async def _saved(
    name: str = "own", lines: Sequence[ConversionLine] = (_LINE,), kind: str = "widgets"
) -> ConversionPlace:
    return await ops.set_place_conversions(kind, name, list(lines))


# -- the list ----------------------------------------------------------------


async def test_the_callers_places_and_the_enabled_ones_shared_with_them_are_listed(
    widgets: _Widgets, admission: _Admission
) -> None:
    shared = {"owner": "bob", "visibility": "shared", "shared_with": ["alice"]}
    widgets.hold("own", _LINE, target="tool")
    widgets.hold("own-disabled", enabled=False)
    widgets.hold("shared", **shared)
    widgets.hold("shared-disabled", enabled=False, **shared)
    widgets.hold("private", owner="bob")

    with bound_caller_identity("alice"):
        listed = await _places()

    assert {name: (place.owner, place.editable, place.target) for name, place in listed.items()} == {
        "own": ("alice", True, "tool"),
        "own-disabled": ("alice", True, None),
        "shared": ("bob", False, None),
    }
    assert {place.kind for place in listed.values()} == {"widgets"}
    # The save is asked about under the name of each of the caller's own places alone.
    assert admission.asked == [
        ("list_widgets", {}),
        ("save_widgets", {"widget_name": "own"}),
        ("save_widgets", {"widget_name": "own-disabled"}),
    ]


async def test_an_own_place_whose_save_the_caller_is_not_admitted_to_is_not_editable(
    widgets: _Widgets, admission: _Admission
) -> None:
    widgets.hold("own")
    widgets.hold("other")
    admission.denied = {"other"}
    with bound_caller_identity("alice"):
        assert {name: place.editable for name, place in (await _places()).items()} == {"own": True, "other": False}


async def test_a_line_names_the_tool_that_counts_for_the_places_owner(
    widgets: _Widgets, admission: _Admission, conversion_lists: ConversionLists
) -> None:
    png = ConversionLine(from_format="image/png", to_format=TEXT)
    conversion_lists.hold(None, "acme_reader")
    conversion_lists.hold(None, "gone", from_format=CSV)
    conversion_lists.hold("bob", "acme_ocr")
    widgets.hold("own", _LINE, _CSV_LINE, png)
    widgets.hold("shared", _LINE, owner="bob", visibility="shared", shared_with="*")

    with bound_caller_identity("alice"):
        listed = await _places()

    assert [(line.from_format, line.tool, line.loaded) for line in listed["own"].conversions] == [
        (PDF, "acme_reader", True),
        (CSV, "gone", False),
        ("image/png", None, False),
    ]
    assert [(line.tool, line.loaded) for line in listed["shared"].conversions] == [("acme_ocr", True)]
    assert conversion_lists.defaults_read == [{"alice", "bob"}]


async def test_each_place_carries_its_owners_name_over_one_read_of_the_names(
    widgets: _Widgets, admission: _Admission, pg: FakeAccessControlPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[dict[str, str]] = []

    async def counted() -> dict[str, str]:
        reads.append(await management.principal_display_names())
        return reads[-1]

    monkeypatch.setattr(ops, "principal_display_names", counted)
    pg.add_principal("alice", display_name="Alice Acme")
    pg.add_principal("bob", display_name="Bob Acme")
    widgets.hold("own")
    for name, owner in (("first", "bob"), ("second", "bob"), ("of-no-record", "carol")):
        widgets.hold(name, owner=owner, visibility="shared", shared_with="*")

    with bound_caller_identity("alice"):
        listed = await _places()

    assert {name: (place.owner, place.owner_display_name) for name, place in listed.items()} == {
        "own": ("alice", "Alice Acme"),
        "first": ("bob", "Bob Acme"),
        "second": ("bob", "Bob Acme"),
        "of-no-record": ("carol", "carol"),
    }
    assert len(reads) == 1


async def test_with_access_control_off_a_place_carries_its_owners_id_as_the_name(
    widgets: _Widgets, admission: _Admission, pg: FakeAccessControlPg, access_control_off: None
) -> None:
    pg.add_principal("alice", display_name="Alice Acme")
    widgets.hold("own")
    with bound_caller_identity("alice"):
        assert (await _places())["own"].owner_display_name == "alice"
        assert (await _saved()).owner_display_name == "alice"


async def test_a_kind_whose_list_the_caller_may_not_read_gives_no_row(widgets: _Widgets, admission: _Admission) -> None:
    gadgets = _Widgets("gadgets")
    gadgets.register()
    gadgets.hold("gadget")
    widgets.hold("widget")
    admission.denied = {"list_widgets"}
    with bound_caller_identity("alice"):
        assert set(await _places()) == {"gadget"}


async def test_a_kind_that_cannot_be_read_fails_the_list(
    widgets: _Widgets, admission: _Admission, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable() -> list[ConversionPlaceRecord]:
        raise RuntimeError("the records cannot be read")

    monkeypatch.setattr(widgets, "list_in_reach", unreadable)
    widgets.register()
    with bound_caller_identity("alice"), pytest.raises(RuntimeError, match="the records cannot be read"):
        await ops.list_conversion_places()


# -- the save ----------------------------------------------------------------


async def test_the_save_hands_the_lines_alone_and_answers_the_row_the_list_gives(
    widgets: _Widgets, admission: _Admission, conversion_lists: ConversionLists
) -> None:
    conversion_lists.hold(None, "acme_ocr")
    widgets.hold("own", target="agent")
    with bound_caller_identity("alice"):
        saved = await _saved(lines=[_LINE, _CSV_LINE])
        assert saved == (await _places())["own"]
        assert (await _saved(lines=[])).conversions == []
    assert widgets.written == [("own", [_LINE, _CSV_LINE]), ("own", [])]


@pytest.mark.parametrize(("recorded", "shown"), [(True, "Alice Acme"), (False, "alice")])
async def test_the_saves_answer_carries_the_owners_name(
    widgets: _Widgets, admission: _Admission, pg: FakeAccessControlPg, recorded: bool, shown: str
) -> None:
    if recorded:
        pg.add_principal("alice", display_name="Alice Acme")
    widgets.hold("own")
    with bound_caller_identity("alice"):
        saved = await _saved()
    assert (saved.owner, saved.owner_display_name) == ("alice", shown)


async def test_a_disabled_place_is_still_its_owners_to_change(widgets: _Widgets, admission: _Admission) -> None:
    widgets.hold("own", enabled=False)
    with bound_caller_identity("alice"):
        await _saved()
    assert widgets.written == [("own", [_LINE])]


@pytest.mark.parametrize("is_admin", [False, True], ids=["a member", "an administrator"])
async def test_a_place_that_is_not_the_callers_is_refused_as_one_that_is_not_there(
    widgets: _Widgets, admission: _Admission, is_admin: bool
) -> None:
    widgets.hold("shared", owner="bob", visibility="shared", shared_with="*")
    widgets.hold("private", owner="bob")
    with bound_caller_identity("alice", is_admin=is_admin):
        for name in ("shared", "private", "nobodys"):
            with pytest.raises(RecordOutOfReachError) as caught:
                await _saved(name)
            assert str(caught.value) == f"widget {name} is not yours or does not exist"
    assert widgets.written == []
    assert "nobodys" not in widgets.held


async def test_the_refusals_come_in_one_order(widgets: _Widgets, admission: _Admission) -> None:
    admission.denied = {"save_widgets"}
    with bound_caller_identity("alice"):
        with pytest.raises(NotFoundError, match="gizmos"):
            await _saved("nobodys", _TWICE, kind="gizmos")
        with pytest.raises(PermissionDeniedError):
            await _saved("nobodys", _TWICE)
        admission.denied = set()
        with pytest.raises(BadRequestError) as caught:
            await _saved("nobodys", _TWICE)
        assert str(caught.value) == f"{PDF} is converted by two lines: a place has one line per from-format"
        with pytest.raises(RecordOutOfReachError):
            await _saved("nobodys")


async def test_the_route_answers_a_line_of_two_equal_formats_in_the_rules_words(widgets: _Widgets) -> None:
    widgets.hold("own")
    given = {"conversions": [{"from_format": PDF, "to_format": PDF}]}
    path = "/api/media-formats/places/widgets/own"
    response = await router.set_place_conversions(json_request("PUT", path, body=given, kind="widgets", name="own"))
    assert (response.status_code, response_json(response)) == (
        422,
        {
            "error": "invalid place's conversions: conversions.0.to_format: Value error, the two formats are the same",
        },
    )
    assert widgets.written == []


async def test_the_route_hands_the_lines_of_its_body_to_the_save(widgets: _Widgets, admission: _Admission) -> None:
    widgets.hold("own")
    given = {"conversions": [_LINE.model_dump()]}
    path = "/api/media-formats/places/widgets/own"
    with bound_caller_identity("alice"):
        response = await router.set_place_conversions(json_request("PUT", path, body=given, kind="widgets", name="own"))
    assert response.status_code == 200
    assert widgets.written == [("own", [_LINE])]


@pytest.mark.parametrize(
    "refusal",
    [
        OwnerEndedError(_kind_of("widgets"), "alice"),
        ConflictError("as the kind says"),
        NotSupportedError("as the kind says"),
        OperationFailedError("as the kind says"),
        CompletionOwedError("the lines are written", "its readers are not yet told", RuntimeError("down")),
    ],
    ids=lambda refusal: type(refusal).__name__,
)
async def test_what_the_kinds_write_raises_is_answered_in_its_words(
    widgets: _Widgets, admission: _Admission, refusal: OperationError
) -> None:
    widgets.hold("own")
    widgets.write_refusal = refusal
    with bound_caller_identity("alice"), pytest.raises(type(refusal)) as caught:
        await _saved()
    assert caught.value is refusal
    assert type(refusal) in operation_metadata_of(ops.set_place_conversions).error_classes


# -- who is admitted, by the terms of the kind's own routes ------------------


@pytest.fixture
async def roles(
    widgets: _Widgets,
    role_holders: FakeAccessControlPg,
    seeded_role_store: Any,
    redis: object,
    route_registry_restored: None,
) -> FakeAccessControlPg:
    """The kind's routes served, and holders of roles over the feature ``widgets``.

    ``writer`` holds an editor-based role with ``write`` on it alone, ``reader`` one with ``read``, and
    ``held-to-reading`` a viewer-based role with ``write``. Each owns the place of its own name.
    """
    commit_generation(route_registry, *widgets.routes())
    held: tuple[tuple[str, str, str, Literal["read", "write"]], ...] = (
        ("writer", "editor", EDITOR_JQ, "write"),
        ("reader", "editor", EDITOR_JQ, "read"),
        ("held-to-reading", "viewer", VIEWER_JQ, "write"),
    )
    for user, tier, condition, level in held:
        role = StoredRole(
            name=f"{user}-role",
            description="",
            base_tier=tier,
            grants={"widgets": level},
            condition=TemplatedText(content=condition),
        )
        await seeded_role_store.create("role", role.name, role.model_dump())
        role_holders.add_policy(
            user, scopes=["*"], condition={"content": condition}, policy_data={ROLE_POINTER_KEY: role.name}
        )
        widgets.hold(user, owner=user)
    return role_holders


async def test_a_role_with_write_on_the_kinds_feature_alone_sets_the_lines(
    widgets: _Widgets, roles: FakeAccessControlPg
) -> None:
    with bound_caller_identity("writer"):
        assert (await _places())["writer"].editable is True
        await _saved("writer")
    assert widgets.written == [("writer", [_LINE])]


@pytest.mark.parametrize("caller", ["reader", "held-to-reading"])
async def test_a_role_that_only_reads_the_kind_sees_its_places_and_sets_no_line(
    widgets: _Widgets, roles: FakeAccessControlPg, caller: str
) -> None:
    with bound_caller_identity(caller):
        assert (await _places())[caller].editable is False
        with pytest.raises(PermissionDeniedError):
            await _saved(caller)
    assert widgets.written == []


@pytest.mark.parametrize(
    "narrowed",
    [{"scopes": ["reports"]}, {"scopes": ["*"], "condition": {"content": '.request.path != "/api/widgets/writer"'}}],
    ids=["scopes", "condition"],
)
async def test_a_key_its_own_policy_keeps_from_the_places_save_sets_no_line(
    widgets: _Widgets, roles: FakeAccessControlPg, narrowed: dict[str, Any]
) -> None:
    roles.add_policy("key-1", policy_data={OWNER_USER_ID_CLAIM: "writer"}, **narrowed)
    with bound_caller_identity("key-1", owner="writer"), pytest.raises(PermissionDeniedError):
        await _saved("writer")
    assert widgets.written == []
