"""A publication is made before anything is published in it: its first version, its name, its kind and the limits."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.publications import PublicationOwnership, PublicationSettings

from tai42_skeleton.operations.errors import BadRequestError, ConflictError, LimitReachedError
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.operations.publications.create import create_publication
from tai42_skeleton.publications import kinds
from tai42_skeleton.publications.bodies import empty_body
from tai42_skeleton.publications.store import publication_store

from .._deployment_settings import set_public_base_url
from .._fakes.access_control_gate import set_caller_resolution_gate, set_execution_gate
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.publications_pg import FakePublicationsPg
from ._making_world import PersonLimits, stand_making_world
from ._pages import PagesKind

pytestmark = pytest.mark.usefixtures("publications_pg")


@pytest.fixture(autouse=True)
def limits(monkeypatch: pytest.MonkeyPatch) -> PersonLimits:
    return stand_making_world(monkeypatch)


@pytest.fixture(autouse=True)
def alice() -> Iterator[None]:
    with bound_caller_identity("alice"):
        yield


@pytest.fixture
def pages() -> Iterator[PagesKind]:
    """The page kind ``pages`` registered, the registry empty again after the test."""
    kind = PagesKind()
    kinds.register_page_kind(kind)
    yield kind
    kinds.reset_page_kind_registry()


async def _owned_by(owner: str, *names: str, kind: str = "files") -> None:
    for name in names:
        ownership = PublicationOwnership(owner=owner)
        await publication_store().create(name, empty_body(kind), ownership, PublicationSettings())


@pytest.mark.parametrize("kind", ["files", "app"])
async def test_a_create_makes_version_one_with_its_kind_and_its_store_alone_and_live(kind: str) -> None:
    made = await create_publication("notes", kind)

    [version] = await publication_store().versions("notes")
    assert (version.version, version.is_current) == (1, True)
    body = made.live.body
    assert body.model_dump(exclude_none=True) == {"kind": kind, "store": body.store}
    assert (made.name, made.kind, made.owner, made.visibility, made.enabled) == (
        "notes",
        kind,
        "alice",
        "private",
        True,
    )
    assert made.address == "https://notes.pages.example.net"
    assert made.test is None


async def test_a_page_kind_is_made_with_the_target_its_check_answers(pages: PagesKind) -> None:
    made = await create_publication("my-page", "pages", target="one")

    assert (made.live.body.kind, made.settings.target) == ("pages", "one")
    assert pages.checked == [("one", "alice")]


@pytest.mark.parametrize("target", [None, "two"])
async def test_a_page_kind_s_target_is_checked_by_the_kind_and_refused_in_its_words(
    pages: PagesKind, publications_pg: FakePublicationsPg, target: str | None
) -> None:
    with pytest.raises(BadRequestError, match=f"^no page of yours has the id {target}$"):
        await create_publication("my-page", "pages", target=target)
    assert pages.checked == [(target, "alice")]
    assert publications_pg.documents == []


@pytest.mark.usefixtures("pages")
async def test_a_kind_the_deployment_does_not_have_is_refused_naming_those_it_has() -> None:
    with pytest.raises(BadRequestError, match=r"^no such kind: polls; the kinds are files, app, pages$"):
        await create_publication("notes", "polls")


async def test_a_name_that_breaks_the_rule_is_refused(publications_pg: FakePublicationsPg) -> None:
    with pytest.raises(BadRequestError, match=r"^a name is lower-case letters, digits and hyphens"):
        await create_publication("My_Notes", "files")
    assert publications_pg.documents == []


async def test_the_platform_s_own_address_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, "https://tai.pages.example.net")
    with pytest.raises(ConflictError, match=r"^tai\.pages\.example\.net is the platform's own address$"):
        await create_publication("tai", "files")


async def test_a_name_another_publication_holds_is_refused_whoever_holds_it() -> None:
    await _owned_by("bob", "notes")
    with pytest.raises(ConflictError, match=r"^a publication named notes exists$") as refused:
        await create_publication("notes", "files")
    assert refused.value.extra == {"field": "name"}


async def test_one_publication_more_than_the_limit_is_refused_over_every_principal_of_the_person(
    limits: PersonLimits,
) -> None:
    limits.override = PersonLimitsOverride(max_publications=2)
    limits.persons = {"alice": ("alice", "alice-work")}
    await _owned_by("alice-work", "work")
    await _owned_by("bob", "his", "his-too")
    await create_publication("notes", "files")

    with pytest.raises(LimitReachedError, match=r"^you have 2 of 2 publications$"):
        await create_publication("more", "files")


async def test_one_app_more_than_the_limit_is_refused_and_files_are_still_taken(limits: PersonLimits) -> None:
    limits.override = PersonLimitsOverride(max_apps=1)
    await _owned_by("alice", "board", kind="app")

    with pytest.raises(LimitReachedError, match=r"^you have 1 of 1 apps$"):
        await create_publication("board-two", "app")
    assert (await create_publication("notes", "files")).kind == "files"


async def test_with_access_control_off_the_deployment_s_principal_owns_it(monkeypatch: pytest.MonkeyPatch) -> None:
    set_execution_gate(monkeypatch, enable=False)
    set_caller_resolution_gate(monkeypatch, enable=False)

    made = await create_publication("notes", "files")
    assert (made.owner, made.runs_as) == ("deployment", "deployment")
    assert (await publication_store().get("notes")).ownership.runs_as_fingerprint == ""
