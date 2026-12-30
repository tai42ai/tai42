"""The caller's own things: every registered kind read through its registration, a page at a time."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Collection, Iterator, Sequence
from typing import Any

import pytest
from tai42_contract.ownership import OwnedRecord
from tai42_kit.ownership import whole_store_registration
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.operations.errors import BadRequestError, OperationFailedError
from tai42_skeleton.operations.my_things import MyThingsPageView, list_my_things

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.team_kinds import GADGETS, KEEPSAKES, MAKER, OTHER, WIDGETS, Gadget, Keepsake, TeamKindStore, Widget


class _World:
    """The three kinds' stores, the names each kind's records were read by, and what moves before such a read."""

    def __init__(self) -> None:
        self.gadgets = TeamKindStore(
            {
                "g-shared": Gadget(owner=MAKER, visibility="shared", shared_with=[OTHER]),
                "a b/c": Gadget(owner=MAKER, enabled=False),
                "g-other": Gadget(owner=OTHER, visibility="shared", shared_with="*"),
            }
        )
        self.keepsakes = TeamKindStore({"k-1": Keepsake(owner=MAKER)})
        self.widgets = TeamKindStore({"w-all": Widget(owner=MAKER, visibility="shared", shared_with="*")})
        self.named: list[tuple[str, tuple[str, ...]]] = []
        self.before_named: Callable[[], None] = lambda: None


def _kept_by(record: OwnedRecord) -> str:
    return f"kept by {record.owner}"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    built = _World()
    app = TaiMCP(name="my-things")
    for kind, store, share_route, label in (
        (WIDGETS, built.widgets, "/api/widgets/{name}/share", None),
        (KEEPSAKES, built.keepsakes, None, _kept_by),
        (GADGETS, built.gadgets, "/api/gadgets/{gadget_id:path}/share", None),
    ):
        registration = whole_store_registration(
            kind, read_all=store.read_all, rewrite=store.rewrite, share_route=share_route, label=label
        )

        async def recorded(
            names: Collection[str], *, key: str = kind.key, read: Any = registration.records_named
        ) -> Sequence[tuple[str, OwnedRecord]]:
            built.before_named()
            built.named.append((key, tuple(names)))
            return await read(names)

        app.ownership.register(dataclasses.replace(registration, records_named=recorded))
    monkeypatch.setattr(instance, "_app", app)
    set_ownership_gate(monkeypatch, enable=True)
    with bound_caller_identity(MAKER):
        yield built
    reset_all_settings()


def _names(page: MyThingsPageView) -> list[tuple[str, str]]:
    return [(item.kind, item.name) for item in page.items]


async def test_every_registered_kind_s_own_records_are_listed_in_kind_then_name_order(world: _World) -> None:
    page = (await list_my_things()).model_dump()

    gadget, keepsake, widget = ({"one": one, "many": f"{one}s"} for one in ("gadget", "keepsake", "widget"))
    assert page == {
        "kinds": [
            {"kind": "gadgets", "noun": gadget, "share_route": "/api/gadgets/{gadget_id:path}/share"},
            {"kind": "keepsakes", "noun": keepsake, "share_route": None},
            {"kind": "widgets", "noun": widget, "share_route": "/api/widgets/{name}/share"},
        ],
        "items": [
            {
                "kind": "gadgets",
                "noun": gadget,
                "name": "a b/c",
                "label": "a b/c",
                "enabled": False,
                "shared_with": None,
                "share_path": "/api/gadgets/a%20b/c/share",
                "unshare_path": "/api/gadgets/a%20b/c/unshare",
            },
            {
                "kind": "gadgets",
                "noun": gadget,
                "name": "g-shared",
                "label": "g-shared",
                "enabled": True,
                "shared_with": [OTHER],
                "share_path": "/api/gadgets/g-shared/share",
                "unshare_path": "/api/gadgets/g-shared/unshare",
            },
            {
                "kind": "keepsakes",
                "noun": keepsake,
                "name": "k-1",
                "label": f"kept by {MAKER}",
                "enabled": True,
                "shared_with": None,
                "share_path": None,
                "unshare_path": None,
            },
            {
                "kind": "widgets",
                "noun": widget,
                "name": "w-all",
                "label": "w-all",
                "enabled": True,
                "shared_with": "*",
                "share_path": "/api/widgets/w-all/share",
                "unshare_path": "/api/widgets/w-all/unshare",
            },
        ],
        "next": None,
    }


async def test_a_key_lists_its_principal_s_things(world: _World) -> None:
    with bound_caller_identity("key-1", owner=MAKER):
        assert len((await list_my_things()).items) == 4


async def test_one_kind_is_listed_alone_beside_every_kind(world: _World) -> None:
    page = await list_my_things(kind="keepsakes")

    assert _names(page) == [("keepsakes", "k-1")]
    assert [kind.kind for kind in page.kinds] == ["gadgets", "keepsakes", "widgets"]
    assert [key for key, _ in world.named] == ["keepsakes"]


@pytest.mark.parametrize("size", [1, 2, 3, 4])
async def test_the_pages_followed_by_their_next_answer_every_thing_once(
    world: _World, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    monkeypatch.setenv("TAI_OWNERSHIP_VIEW_PAGE_SIZE", str(size))
    reset_all_settings()

    page = await list_my_things()
    seen = _names(page)
    while page.next is not None:
        assert len(page.items) == size
        assert (page.next.kind, page.next.name) == seen[-1]
        page = await list_my_things(after_kind=page.next.kind, after_name=page.next.name)
        seen += _names(page)

    assert seen == [("gadgets", "a b/c"), ("gadgets", "g-shared"), ("keepsakes", "k-1"), ("widgets", "w-all")]
    assert [name for _, names in world.named for name in names] == [name for _, name in seen]


async def test_a_record_that_left_the_caller_between_the_two_reads_is_left_out(world: _World) -> None:
    def move() -> None:
        world.gadgets.records["g-shared"] = Gadget(owner=OTHER)

    world.before_named = move

    assert _names(await list_my_things(kind="gadgets")) == [("gadgets", "a b/c")]


@pytest.mark.parametrize("query", [{"kind": "gizmos"}, {"after_kind": "gizmos", "after_name": "x"}])
async def test_a_kind_nothing_registers_is_refused(world: _World, query: dict[str, str]) -> None:
    with pytest.raises(BadRequestError, match=r"^kind gizmos is not a registered kind$"):
        await list_my_things(**query)


@pytest.mark.parametrize("query", [{"after_kind": "gadgets"}, {"after_name": "g-1"}])
async def test_a_cursor_given_by_half_is_refused(world: _World, query: dict[str, str]) -> None:
    with pytest.raises(BadRequestError, match=r"^after_kind and after_name are given together$"):
        await list_my_things(**query)


async def test_no_acting_principal_is_refused(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tai42_skeleton.operations.my_things.acting_owner", lambda: None)
    with pytest.raises(OperationFailedError, match="no principal acts"):
        await list_my_things()


async def test_a_name_s_slash_stays_inside_the_one_segment_its_kind_s_route_gives_it(world: _World) -> None:
    world.widgets.records["a b/c"] = Widget(owner=MAKER)

    page = await list_my_things(kind="widgets")

    assert [(item.name, item.share_path, item.unshare_path) for item in page.items] == [
        ("a b/c", "/api/widgets/a%20b%2Fc/share", "/api/widgets/a%20b%2Fc/unshare"),
        ("w-all", "/api/widgets/w-all/share", "/api/widgets/w-all/unshare"),
    ]
