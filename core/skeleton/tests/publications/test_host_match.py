"""Which publication's version a host names: the platform's own host first, then a label, then a custom domain."""

from __future__ import annotations

import pytest
from tai42_contract.publications import PublicationSettings, PublicationVersionBody

from tai42_skeleton.operations.limits.defaults import PersonSettingsDefaults
from tai42_skeleton.operations.limits.effective import EffectiveLimits, values_in_effect
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.publications import previews, surface
from tai42_skeleton.publications.host_match import PublishedVersion, published_at
from tai42_skeleton.publications.settings_store import PublicationSettingsRow
from tai42_skeleton.publications.store import PublicationStore, publication_store
from tai42_skeleton.publications.visitor_pages import NOTHING_HERE, NOTHING_PUBLISHED, VisitorCase

from .._fakes.publications_pg import FakePublicationsPg
from ._published_world import PLATFORM_ANSWER, PLATFORM_HOST, PUBLISH_DOMAIN, made, publish, publish_under, visitor

_NOTES = f"notes.{PUBLISH_DOMAIN}"


@pytest.fixture(autouse=True)
def deployment(monkeypatch: pytest.MonkeyPatch, publications_pg: FakePublicationsPg) -> None:
    """Publications stand under ``pages.example.net``, the platform at ``tai.example.net``."""
    publish_under(monkeypatch)


@pytest.fixture
def no_store_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(*_args: object) -> None:
        raise AssertionError("the host cost a read of the store")

    for method in ("get", "by_domain", "version_by_preview"):
        monkeypatch.setattr(PublicationStore, method, read)


def _grant_not_live(monkeypatch: pytest.MonkeyPatch, *, granted: bool) -> None:
    async def limits(principal_id: str) -> EffectiveLimits:
        return EffectiveLimits(
            person=Person(key=principal_id, principal_ids=(principal_id,)),
            values=values_in_effect(PersonLimitsOverride(publish_not_live=granted), PersonSettingsDefaults()),
        )

    monkeypatch.setattr(previews, "effective_limits", limits)


def _served(found: PublishedVersion | VisitorCase | None) -> tuple[str, PublicationVersionBody]:
    assert isinstance(found, PublishedVersion)
    return found.record.name, found.body


# -- the platform's hosts -----------------------------------------------------


@pytest.mark.parametrize("domain", [None, "example.net", PUBLISH_DOMAIN], ids=["equal", "above", "apart"])
@pytest.mark.parametrize("header", [PLATFORM_HOST, f"{PLATFORM_HOST}:8443", "TAI.Example.NET"])
@pytest.mark.usefixtures("no_store_read")
async def test_the_platform_s_own_host_is_the_platform_s(
    monkeypatch: pytest.MonkeyPatch, domain: str | None, header: str
) -> None:
    publish_under(monkeypatch, domain)
    assert (await visitor(header).get("/")).text == PLATFORM_ANSWER


@pytest.mark.parametrize("host", [_NOTES, "www.example.org", PLATFORM_HOST])
@pytest.mark.parametrize(
    "off",
    [{"base_url": None}, {"domain": None, "base_url": "http://127.0.0.1:8000"}, {"routes": False}],
    ids=["no base URL", "the domain is an address", "no publications' routes"],
)
@pytest.mark.usefixtures("no_store_read")
async def test_every_host_is_the_platform_s_while_nothing_is_published(
    monkeypatch: pytest.MonkeyPatch, off: dict, host: str
) -> None:
    publish_under(monkeypatch, **off)
    assert await published_at(host) is None


@pytest.mark.parametrize("header", ["10.0.0.7:8000", "[::1]:8000", "localhost:8000", "", "not a host"])
@pytest.mark.usefixtures("no_store_read")
async def test_a_host_no_publication_can_have_costs_no_read(header: str) -> None:
    assert (await visitor(header).get("/health")).text == PLATFORM_ANSWER


@pytest.mark.parametrize("host", ["www.example.org", PUBLISH_DOMAIN, f"a.notes.{PUBLISH_DOMAIN}", f".{PUBLISH_DOMAIN}"])
async def test_a_host_no_publication_has_is_the_platform_s(host: str) -> None:
    await made("notes")
    assert await published_at(host) is None


# -- a label under the publish domain -----------------------------------------


async def test_a_label_names_a_publication_s_live_version() -> None:
    await made("notes")
    live = await publish("notes")
    await publish("notes", live=False)
    assert _served(await published_at(_NOTES)) == ("notes", live)


@pytest.mark.parametrize("domain", [None, "example.net"], ids=["equal", "above"])
async def test_a_label_stands_beside_the_platform_s_host(monkeypatch: pytest.MonkeyPatch, domain: str | None) -> None:
    publish_under(monkeypatch, domain)
    record = await made("notes")
    assert _served(await published_at(f"notes.{domain or PLATFORM_HOST}")) == ("notes", record.live.body)


@pytest.mark.parametrize("header", [_NOTES, f"notes.{PUBLISH_DOMAIN}:8443", "NOTES.Pages.Example.Net"])
async def test_the_header_s_port_and_case_name_nothing(monkeypatch: pytest.MonkeyPatch, header: str) -> None:
    asked: list[str] = []

    async def match(host: str) -> VisitorCase:
        asked.append(host)
        return NOTHING_HERE

    monkeypatch.setattr(surface, "published_at", match)
    await visitor(header).get("/")
    assert asked == [_NOTES]


async def test_a_label_that_names_no_publication_has_nothing_there() -> None:
    assert await published_at(_NOTES) is NOTHING_HERE


async def test_a_disabled_publication_has_nothing_there() -> None:
    record = await made("notes", settings=PublicationSettings(domain="www.example.org"), enabled=False)
    hosts = [_NOTES, f"notes--{record.live.body.preview}.{PUBLISH_DOMAIN}", "www.example.org"]
    assert [await published_at(host) for host in hosts] == [NOTHING_HERE] * 3


@pytest.mark.parametrize("kind", ["files", "app"])
async def test_a_live_version_with_no_files_has_nothing_published(kind: str) -> None:
    await made("notes", kind, content=False)
    assert await published_at(_NOTES) is NOTHING_PUBLISHED


async def test_a_page_kind_needs_no_files() -> None:
    record = await made("news", "pages", content=False)
    assert _served(await published_at(f"news.{PUBLISH_DOMAIN}")) == ("news", record.live.body)


# -- a preview label ----------------------------------------------------------


async def test_a_preview_label_names_any_version_of_files() -> None:
    first = (await made("my-notes")).live.body
    live = await publish("my-notes")
    newest = await publish("my-notes", live=False)
    for body in (first, live, newest):
        assert _served(await published_at(f"my-notes--{body.preview}.{PUBLISH_DOMAIN}")) == ("my-notes", body)


@pytest.mark.parametrize("label", ["notes--00000000", "notes--", "notes--a--b", "other--{preview}"])
async def test_a_preview_label_no_version_carries_has_nothing_there(label: str) -> None:
    record = await made("notes")
    await made("other")
    host = f"{label.format(preview=record.live.body.preview)}.{PUBLISH_DOMAIN}"
    assert await published_at(host) is NOTHING_HERE


async def test_a_renamed_publication_s_old_labels_name_nothing() -> None:
    body = (await made("notes")).live.body
    await publication_store().rename("notes", "diary")
    assert await published_at(f"notes--{body.preview}.{PUBLISH_DOMAIN}") is NOTHING_HERE
    assert _served(await published_at(f"diary--{body.preview}.{PUBLISH_DOMAIN}")) == ("diary", body)


async def test_an_app_s_version_under_test_alone_answers_at_its_preview_label(monkeypatch: pytest.MonkeyPatch) -> None:
    _grant_not_live(monkeypatch, granted=True)
    live = (await made("board", "app")).live.body
    under_test = await publish("board", live=False)
    assert _served(await published_at(f"board--{under_test.preview}.{PUBLISH_DOMAIN}")) == ("board", under_test)
    assert await published_at(f"board--{live.preview}.{PUBLISH_DOMAIN}") is NOTHING_HERE


@pytest.mark.parametrize(("kind", "more"), [("files", []), ("pages", []), ("app", ["tools"])])
async def test_a_preview_reads_its_record_and_its_version_and_an_app_s_its_settings_too(
    monkeypatch: pytest.MonkeyPatch, publications_pg: FakePublicationsPg, kind: str, more: list[str]
) -> None:
    _grant_not_live(monkeypatch, granted=True)
    await made("board", kind)
    previewed = await publish("board", live=False)
    publications_pg.executed.clear()
    assert _served(await published_at(f"board--{previewed.preview}.{PUBLISH_DOMAIN}")) == ("board", previewed)
    # The first column each statement selects: the record's id, the version's number, the settings' tools.
    read = [statement.removeprefix("SELECT ").partition(",")[0] for statement in publications_pg.executed]
    assert read == ["d.id", "v.version", *more]


async def test_an_app_s_preview_answers_no_more_once_its_owner_lost_the_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    _grant_not_live(monkeypatch, granted=False)
    await made("board", "app")
    under_test = await publish("board", live=False)
    assert await published_at(f"board--{under_test.preview}.{PUBLISH_DOMAIN}") is NOTHING_HERE


async def test_a_version_is_handed_on_with_its_number_and_the_settings_its_match_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _grant_not_live(monkeypatch, granted=True)
    await made("board", "app", settings=PublicationSettings(tools=["page_double"]))
    under_test = await publish("board", live=False)
    live = await published_at(f"board.{PUBLISH_DOMAIN}")
    previewed = await published_at(f"board--{under_test.preview}.{PUBLISH_DOMAIN}")
    assert isinstance(live, PublishedVersion)
    assert isinstance(previewed, PublishedVersion)
    assert (live.number, live.settings) == (1, None)
    row = PublicationSettingsRow(PublicationSettings(tools=["page_double"]), under_test.preview)
    assert (previewed.number, previewed.settings) == (2, row)


# -- a custom domain ----------------------------------------------------------


async def test_a_custom_domain_names_the_live_version_beside_the_publication_s_own_address() -> None:
    await made("notes", settings=PublicationSettings(domain="www.example.org"))
    live = await publish("notes")
    assert _served(await published_at("www.example.org")) == ("notes", live)
    assert _served(await published_at(_NOTES)) == ("notes", live)
