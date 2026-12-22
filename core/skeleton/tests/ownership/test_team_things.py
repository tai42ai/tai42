"""The administrator's existence view of the team things, and what each of its three acts reaches."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.ownership import team_things
from tai42_skeleton.ownership.team_thing_refusals import (
    AlreadyOwnedError,
    NotAPersonError,
    PrincipalMissingError,
    TeamThingOutOfReachError,
    UnregisteredTeamKindError,
)
from tai42_skeleton.ownership.team_things import (
    TeamThingCursor,
    TeamThingRow,
    another_makers_team_thing,
    disable_team_thing,
    enable_team_thing,
    list_team_things,
    transfer_receiver,
)

from .._fakes.team_kinds import ADMIN, MAKER, OTHER, SERVICE, TeamKindStore, installed_team_kinds


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, TeamKindStore]]:
    yield installed_team_kinds(monkeypatch)
    reset_all_settings()


def _rows(*pairs: tuple[str, str, str, bool]) -> list[TeamThingRow]:
    return [TeamThingRow(kind=kind, name=name, owner=owner, enabled=enabled) for kind, name, owner, enabled in pairs]


async def test_the_view_lists_others_private_or_disabled_things_and_the_caller_s_own_disabled_ones(
    stores: dict[str, TeamKindStore],
) -> None:
    page = await list_team_things(ADMIN, owners=None, kind=None, after=None)

    assert page.items == _rows(
        ("gadgets", "g-maker-private", MAKER, True),
        ("gadgets", "g-maker-shared-disabled", MAKER, False),
        ("gadgets", "g-other-private", OTHER, True),
        ("gadgets", "g-own-disabled", ADMIN, False),
        ("widgets", "w-maker-private", MAKER, True),
    )
    assert page.next is None


async def test_a_full_page_names_its_last_row_and_the_next_page_goes_on_from_it(
    stores: dict[str, TeamKindStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_OWNERSHIP_VIEW_PAGE_SIZE", "4")
    reset_all_settings()

    first = await list_team_things(ADMIN, owners=None, kind=None, after=None)
    second = await list_team_things(ADMIN, owners=None, kind=None, after=first.next)

    assert [row.name for row in first.items] == [
        "g-maker-private",
        "g-maker-shared-disabled",
        "g-other-private",
        "g-own-disabled",
    ]
    assert first.next == TeamThingCursor(kind="gadgets", name="g-own-disabled")
    assert second.items == _rows(("widgets", "w-maker-private", MAKER, True))
    assert second.next is None


async def test_a_last_page_its_rows_fill_exactly_names_no_next_page(
    stores: dict[str, TeamKindStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_OWNERSHIP_VIEW_PAGE_SIZE", "5")
    reset_all_settings()

    page = await list_team_things(ADMIN, owners=None, kind=None, after=None)

    assert [row.name for row in page.items] == [
        "g-maker-private",
        "g-maker-shared-disabled",
        "g-other-private",
        "g-own-disabled",
        "w-maker-private",
    ]
    assert page.next is None


@pytest.mark.parametrize(
    ("after", "gadgets_asked", "widgets_asked"),
    [
        (None, [(5, None)], [(1, None)]),
        (
            TeamThingCursor(kind="gadgets", name="g-maker-shared-disabled"),
            [(5, "g-maker-shared-disabled")],
            [(3, None)],
        ),
        (TeamThingCursor(kind="widgets", name="w-a"), [], [(5, "w-a")]),
    ],
    ids=["first-page", "cursor-in-the-first-kind", "cursor-in-the-second-kind"],
)
async def test_each_kind_the_page_reaches_is_asked_for_one_row_more_than_the_page_still_needs(
    stores: dict[str, TeamKindStore],
    monkeypatch: pytest.MonkeyPatch,
    after: TeamThingCursor | None,
    gadgets_asked: list[tuple[int, str | None]],
    widgets_asked: list[tuple[int, str | None]],
) -> None:
    monkeypatch.setenv("TAI_OWNERSHIP_VIEW_PAGE_SIZE", "4")
    reset_all_settings()

    await list_team_things(ADMIN, owners=None, kind=None, after=after)

    assert [(query.limit, query.after_name) for query in stores["gadgets"].asked] == gadgets_asked
    assert [(query.limit, query.after_name) for query in stores["widgets"].asked] == widgets_asked


async def test_the_view_narrows_to_the_owners_and_the_kind_given(stores: dict[str, TeamKindStore]) -> None:
    by_owner = await list_team_things(ADMIN, owners=[OTHER, ADMIN], kind=None, after=None)
    by_kind = await list_team_things(ADMIN, owners=[MAKER], kind="widgets", after=None)

    assert [row.name for row in by_owner.items] == ["g-other-private", "g-own-disabled"]
    assert by_kind.items == _rows(("widgets", "w-maker-private", MAKER, True))


@pytest.mark.parametrize("kind", ["sprockets", "keepsakes"])
async def test_the_view_refuses_a_kind_no_team_thing_is_registered_under(
    stores: dict[str, TeamKindStore], kind: str
) -> None:
    with pytest.raises(UnregisteredTeamKindError, match=rf"^kind {kind} is not a registered team-thing kind$"):
        await list_team_things(ADMIN, owners=None, kind=kind, after=None)
    with pytest.raises(UnregisteredTeamKindError):
        await list_team_things(ADMIN, owners=None, kind=None, after=TeamThingCursor(kind=kind, name="a"))


async def test_the_view_refuses_an_owner_no_principal_bears(stores: dict[str, TeamKindStore]) -> None:
    with pytest.raises(PrincipalMissingError, match=r"^principal p-ghost does not exist$"):
        await list_team_things(ADMIN, owners=["p-ghost"], kind=None, after=None)


async def test_the_disable_disables_another_maker_s_private_thing(stores: dict[str, TeamKindStore]) -> None:
    row = await disable_team_thing(ADMIN, "gadgets", "g-maker-private")

    assert row == TeamThingRow(name="g-maker-private", kind="gadgets", owner=MAKER, enabled=False)
    assert stores["gadgets"].writes == [("g-maker-private", False)]


async def test_a_disabled_thing_disabled_again_is_answered_unchanged(stores: dict[str, TeamKindStore]) -> None:
    row = await disable_team_thing(ADMIN, "gadgets", "g-maker-shared-disabled")

    assert row.enabled is False
    assert stores["gadgets"].writes == []


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        ("gadgets", "g-own-enabled"),
        ("gadgets", "g-own-disabled"),
        ("gadgets", "g-maker-shared"),
        ("gadgets", "g-none"),
        ("keepsakes", "k-maker"),
    ],
)
async def test_the_transfer_and_the_disable_reach_no_record_but_another_maker_s_listed_one(
    stores: dict[str, TeamKindStore], kind: str, name: str
) -> None:
    noun = "keepsake" if kind == "keepsakes" else "gadget"
    text = f"^{noun} {name} is not a team thing the administrator may act on or does not exist$"
    with pytest.raises(TeamThingOutOfReachError, match=text):
        await disable_team_thing(ADMIN, kind, name)
    with pytest.raises(TeamThingOutOfReachError, match=text):
        await another_makers_team_thing(ADMIN, kind, name)
    assert stores["gadgets"].writes == []


async def test_an_act_on_a_kind_never_registered_is_refused_as_the_view_refuses_it(
    stores: dict[str, TeamKindStore],
) -> None:
    with pytest.raises(UnregisteredTeamKindError, match=r"^kind sprockets is not a registered team-thing kind$"):
        await disable_team_thing(ADMIN, "sprockets", "s-1")


@pytest.mark.parametrize("name", ["g-own-disabled", "g-maker-shared-disabled"])
async def test_the_enable_enables_a_disabled_thing_the_view_lists(stores: dict[str, TeamKindStore], name: str) -> None:
    row = await enable_team_thing(ADMIN, "gadgets", name)

    assert row.enabled is True
    assert stores["gadgets"].writes == [(name, True)]


async def test_another_maker_s_private_enabled_thing_enabled_again_is_answered_unchanged(
    stores: dict[str, TeamKindStore],
) -> None:
    row = await enable_team_thing(ADMIN, "gadgets", "g-maker-private")

    assert row == TeamThingRow(name="g-maker-private", kind="gadgets", owner=MAKER, enabled=True)
    assert stores["gadgets"].writes == []


@pytest.mark.parametrize("name", ["g-own-enabled", "g-maker-shared", "g-none"])
async def test_the_enable_reaches_no_record_the_view_does_not_list(stores: dict[str, TeamKindStore], name: str) -> None:
    with pytest.raises(TeamThingOutOfReachError):
        await enable_team_thing(ADMIN, "gadgets", name)


async def test_a_transfer_goes_to_a_person_s_principal_that_does_not_own_the_thing(
    stores: dict[str, TeamKindStore],
) -> None:
    thing = await another_makers_team_thing(ADMIN, "gadgets", "g-maker-private")

    assert await transfer_receiver(thing, OTHER) == OTHER
    assert await transfer_receiver(thing, ADMIN) == ADMIN


async def test_a_transfer_s_receiver_is_refused_with_its_text(stores: dict[str, TeamKindStore]) -> None:
    thing = await another_makers_team_thing(ADMIN, "gadgets", "g-maker-private")

    with pytest.raises(PrincipalMissingError, match=r"^principal p-ghost does not exist$"):
        await transfer_receiver(thing, "p-ghost")
    with pytest.raises(NotAPersonError, match=rf"^principal {SERVICE} is not a person's$"):
        await transfer_receiver(thing, SERVICE)
    with pytest.raises(AlreadyOwnedError, match=rf"^gadget g-maker-private is {MAKER}'s already$"):
        await transfer_receiver(thing, MAKER)


async def test_with_access_control_off_the_deployment_s_own_principal_is_the_one_there_is(
    stores: dict[str, TeamKindStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = AccessControlSettings(enable=False)
    monkeypatch.setattr(team_things, "access_control_settings", lambda: settings)

    page = await list_team_things("deployment", owners=["deployment"], kind=None, after=None)

    assert page.items == []
    with pytest.raises(PrincipalMissingError):
        await list_team_things("deployment", owners=[MAKER], kind=None, after=None)
