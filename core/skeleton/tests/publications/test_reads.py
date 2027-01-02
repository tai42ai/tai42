"""The publications' reads: whose publications are answered, their versions' preview addresses, an app's state and
the publishing facts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.publications import (
    PublicationOwnership,
    PublicationSettings,
    PublicationVersionBody,
    PublishedFiles,
    UploadSource,
)

from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.limits.defaults import PersonSettingsDefaults
from tai42_skeleton.operations.limits.effective import EffectiveLimits, values_in_effect
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.operations.publications.app import get_publication_app
from tai42_skeleton.operations.publications.publishing import get_publishing
from tai42_skeleton.operations.publications.reads import (
    get_publication,
    get_publication_version,
    list_publication_versions,
    list_publications,
)
from tai42_skeleton.operations.publications.views import published_version_view
from tai42_skeleton.publications import kinds, previews
from tai42_skeleton.publications.app_rows import AppRow
from tai42_skeleton.publications.bodies import content_body, empty_body
from tai42_skeleton.publications.store import PublicationRecord, publication_store

from .._deployment_settings import set_public_base_url, set_publish_domain
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import every_role_reads_every_feature, set_ownership_gate
from .._fakes.publication_app_rows import MemoryAppRows, install_app_rows
from ._owner_names import name_the_owners
from ._pages import PagesKind

pytestmark = pytest.mark.usefixtures("publications_pg")

_FILES = PublishedFiles(count=2, bytes=11)
_STARTED_AT = datetime(2030, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def published_at_example_net(monkeypatch: pytest.MonkeyPatch) -> None:
    """Publications stand under ``pages.example.net``."""
    set_public_base_url(monkeypatch, "https://tai.example.net")
    set_publish_domain(monkeypatch, "pages.example.net")


@pytest.fixture(autouse=True)
def every_record_in_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control is off, so that a test of whose record it is turns it on."""
    set_ownership_gate(monkeypatch, enable=False)


@pytest.fixture(autouse=True)
def owners_named(monkeypatch: pytest.MonkeyPatch) -> None:
    name_the_owners(monkeypatch)


@pytest.fixture(autouse=True)
def app_rows(monkeypatch: pytest.MonkeyPatch) -> MemoryAppRows:
    return install_app_rows(monkeypatch, MemoryAppRows())


class Limits:
    """The per-person limits: ``granted`` publish without going live, and ``asked`` is whose limits were read."""

    def __init__(self) -> None:
        self.granted = {"alice"}
        self.asked: list[str] = []

    async def effective(self, principal_id: str) -> EffectiveLimits:
        self.asked.append(principal_id)
        override = PersonLimitsOverride(publish_not_live=principal_id in self.granted)
        return EffectiveLimits(
            person=Person(key=principal_id, principal_ids=(principal_id,)),
            values=values_in_effect(override, PersonSettingsDefaults()),
        )


@pytest.fixture(autouse=True)
def limits(monkeypatch: pytest.MonkeyPatch) -> Limits:
    limits = Limits()
    monkeypatch.setattr(previews, "effective_limits", limits.effective)
    return limits


def _content(held: PublicationVersionBody) -> PublicationVersionBody:
    return content_body(held, files=_FILES, source=UploadSource())


async def _created(
    name: str, kind: str = "files", settings: PublicationSettings | None = None, **owned: Any
) -> PublicationRecord:
    """The publication ``name`` with no content yet, alice's unless ``owned`` says otherwise."""
    ownership = PublicationOwnership.model_validate({"owner": "alice", **owned})
    return await publication_store().create(name, empty_body(kind), ownership, settings or PublicationSettings())


async def _published(name: str, *, live: bool = True) -> PublicationVersionBody:
    """The body of a version of ``name`` just published."""
    body = _content((await publication_store().get(name)).live.body)
    await publication_store().publish(name, body, live=live)
    return body


async def _disable(name: str) -> None:
    record = await publication_store().get(name)
    await publication_store().set_ownership(name, record.ownership.rewritten({"enabled": False}))


async def _previews(name: str) -> dict[int, tuple[bool, str | None]]:
    return {
        version.version: (version.preview_answers, version.preview_address)
        for version in await list_publication_versions(name)
    }


def _preview_address(name: str, body: PublicationVersionBody) -> str:
    return f"https://{name}--{body.preview}.pages.example.net"


async def test_the_list_carries_the_live_version_s_files_and_the_test_version_s_number(
    app_rows: MemoryAppRows,
) -> None:
    board = await _created("board", "app", PublicationSettings(domain="board.example.org"))
    await _published("board")
    await _published("board", live=False)
    app_rows.rows[board.document_id, "live"] = AppRow(starting=True)
    await _created("atlas", shared_with=["bob"], visibility="shared")

    atlas, listed = (await list_publications()).items

    assert atlas.model_dump() == {
        "name": "atlas",
        "kind": "files",
        "owner": "alice",
        "owner_display_name": "Alice",
        "visibility": "shared",
        "shared_with": ["bob"],
        "enabled": True,
        "address": "https://atlas.pages.example.net",
        "domain": None,
        "live_version": 1,
        "files": None,
        "test_version": None,
        "app_state": None,
    }
    assert (listed.name, listed.live_version, listed.files, listed.test_version) == ("board", 2, _FILES, 3)
    assert (listed.domain, listed.app_state) == ("board.example.org", "starting")


async def test_the_list_and_the_read_name_the_owner_by_its_id_where_it_has_no_principal_row() -> None:
    await _created("atlas", owner="bob")
    await _created("board", owner="carol")

    assert [entry.owner_display_name for entry in (await list_publications()).items] == ["Bob", "carol"]
    assert (await get_publication("atlas")).owner_display_name == "Bob"
    assert (await get_publication("board")).owner_display_name == "carol"


async def test_an_app_with_no_files_is_listed_with_nothing_published() -> None:
    await _created("board", "app")
    [listed] = (await list_publications()).items
    assert listed.app_state == "nothing published"


async def test_the_list_reads_an_owner_s_limits_once_and_only_where_a_version_may_be_under_test(
    limits: Limits,
) -> None:
    for name in ("board", "chart"):
        await _created(name, "app")
        await _published(name, live=False)
    await _created("dials", "app", owner="bob")
    await _published("dials", live=False)
    await _created("notes", owner="carol")

    listed = {entry.name: entry.test_version for entry in (await list_publications()).items}

    assert listed == {"board": 2, "chart": 2, "dials": None, "notes": None}
    assert sorted(limits.asked) == ["alice", "bob"]


async def test_the_list_is_the_caller_s_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    every_role_reads_every_feature(monkeypatch)
    shared = {"visibility": "shared", "shared_with": ["bob"]}
    await _created("closed", **shared)
    await _disable("closed")
    await _created("own", owner="bob")
    await _created("private")
    await _created("shared", **shared)

    with bound_caller_identity("bob"):
        assert [entry.name for entry in (await list_publications()).items] == ["own", "shared"]
    with bound_caller_identity("alice"):
        assert [entry.name for entry in (await list_publications()).items] == ["closed", "private", "shared"]


@pytest.mark.parametrize(
    "read",
    [
        get_publication,
        list_publication_versions,
        lambda name: get_publication_version(name, "1"),
        get_publication_app,
    ],
    ids=["publication", "versions", "version", "app"],
)
async def test_each_read_of_one_publication_is_a_read_act(monkeypatch: pytest.MonkeyPatch, read: Any) -> None:
    every_role_reads_every_feature(monkeypatch)
    await _created("private", "app")
    await _created("shared", "app", visibility="shared", shared_with=["bob"])

    with bound_caller_identity("bob"):
        await read("shared")
        for name in ("private", "nowhere"):
            with pytest.raises(RecordOutOfReachError, match=f"publication {name} is not yours or does not exist"):
                await read(name)
        await _disable("shared")
        with pytest.raises(RecordDisabledError):
            await read("shared")


async def test_a_publication_is_read_with_its_settings_and_its_version_under_test() -> None:
    settings = PublicationSettings(tools=["echo"], sandbox_profile="small", domain="board.example.org")
    await _created("board", "app", settings, runs_as="alice", runs_as_fingerprint="anchor")
    live = await _published("board")
    tested = await _published("board", live=False)

    board = await get_publication("board")

    assert (board.name, board.kind, board.address) == ("board", "app", "https://board.pages.example.net")
    assert (board.live.version, board.live.body) == (2, live)
    assert (board.settings, board.runs_as) == (settings, "alice")
    assert board.test is not None
    assert (board.test.version, board.test.body, board.test.is_test) == (3, tested, True)
    assert (board.test.preview_answers, board.test.preview_address) == (True, _preview_address("board", tested))


async def test_a_publication_with_no_settings_row_is_read_with_the_defaults() -> None:
    await _created("atlas")
    atlas = await get_publication("atlas")
    assert (atlas.settings, atlas.runs_as, atlas.test) == (PublicationSettings(), None, None)


async def test_every_version_of_files_with_content_has_a_preview_address_that_answers() -> None:
    await _created("atlas")
    older = await _published("atlas")
    newer = await _published("atlas", live=False)

    versions = await list_publication_versions("atlas")

    assert [(version.version, version.is_live, version.is_test) for version in versions] == [
        (1, False, False),
        (2, True, False),
        (3, False, False),
    ]
    assert [version.body for version in versions[1:]] == [older, newer]
    assert await _previews("atlas") == {
        1: (False, None),
        2: (True, _preview_address("atlas", older)),
        3: (True, _preview_address("atlas", newer)),
    }


async def test_an_app_s_version_under_test_alone_has_a_preview_address_while_the_owner_has_the_grant(
    limits: Limits,
) -> None:
    await _created("board", "app")
    await _published("board")
    await _published("board", live=False)
    tested = await _published("board", live=False)
    silent = (False, None)

    assert [version.is_test for version in await list_publication_versions("board")] == [False, False, False, True]
    assert await _previews("board") == {1: silent, 2: silent, 3: silent, 4: (True, _preview_address("board", tested))}

    limits.granted.clear()

    assert not any(version.is_test for version in await list_publication_versions("board"))
    assert await _previews("board") == dict.fromkeys(range(1, 5), silent)
    assert (await get_publication("board")).test is None
    assert [entry.test_version for entry in (await list_publications()).items] == [None]


async def test_no_preview_address_of_a_disabled_publication_answers() -> None:
    await _created("atlas")
    await _published("atlas")
    await _disable("atlas")
    assert await _previews("atlas") == {1: (False, None), 2: (False, None)}


async def test_a_page_kind_s_version_has_no_preview_address() -> None:
    await _created("front", "pages", PublicationSettings(target="one"))
    assert await _previews("front") == {1: (False, None)}


async def test_one_version_is_read_as_the_list_gives_it() -> None:
    await _created("board", "app")
    await _published("board")
    await _published("board", live=False)
    versions = await list_publication_versions("board")
    assert [await get_publication_version("board", str(number)) for number in (1, 2, 3)] == versions


async def test_a_version_that_is_not_there_or_is_no_number_is_refused() -> None:
    await _created("atlas")
    with pytest.raises(NotFoundError, match="publication atlas has no version 2"):
        await get_publication_version("atlas", "2")
    with pytest.raises(BadRequestError, match="version must be an integer"):
        await get_publication_version("atlas", "latest")


async def test_a_published_version_is_answered_with_the_publication_s_address() -> None:
    record = await _created("atlas")
    body = _content(record.live.body)
    version = await publication_store().publish("atlas", body, live=False)

    view = await published_version_view(record, version)

    assert (view.version, view.is_live, view.address) == (2, False, "https://atlas.pages.example.net")
    assert view.preview_address == _preview_address("atlas", body)


async def test_an_app_is_read_with_the_state_of_both_its_sandboxes(app_rows: MemoryAppRows) -> None:
    board = await _created("board", "app", PublicationSettings(sandbox_profile="small"))
    await _published("board")
    await _published("board", live=False)
    app_rows.rows[board.document_id, "live"] = AppRow(
        held_version=1,
        held_profile="large",
        started_at=_STARTED_AT,
        start_outcome="start_failed",
        start_error="exited 1",
        start_output="no such file",
    )

    app = await get_publication_app("board")

    assert app.live.model_dump() == {
        "state": "failed",
        "version": 2,
        "held_version": 1,
        "held_profile": "large",
        "started_at": _STARTED_AT,
        "start_error": "exited 1",
        "start_output": "no such file",
    }
    assert (app.test.state, app.test.version, app.test.held_version) == ("asleep", 3, None)
    assert app.sandbox_profile == "small"


async def test_an_app_s_sandboxes_have_nothing_published_with_no_files_and_no_version_under_test(
    limits: Limits,
) -> None:
    await _created("board", "app")
    await _published("board", live=False)
    limits.granted.clear()

    app = await get_publication_app("board")

    assert (app.live.state, app.live.version) == ("nothing published", None)
    assert (app.test.state, app.test.version) == ("nothing published", None)


async def test_a_publication_of_another_kind_has_no_app() -> None:
    await _created("atlas")
    with pytest.raises(BadRequestError, match="a files publication has no app"):
        await get_publication_app("atlas")


async def test_the_publishing_facts_name_the_domain_the_platform_s_address_and_the_page_kinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(kinds, "_GENERATION", type(kinds._GENERATION)(dict))
    kinds.register_page_kind(PagesKind())
    set_public_base_url(monkeypatch, "https://TAI.example.net:443/base/")

    facts = await get_publishing()

    assert facts.model_dump() == {
        "domain": "pages.example.net",
        "source": "setting",
        "scheme": "https",
        "platform_host": "tai.example.net",
        "base_url": "https://tai.example.net/base",
        "kinds": [{"name": "pages", "label": "Pages", "target_help": "The id of a page of yours."}],
    }


async def test_the_publishing_facts_are_refused_while_publishing_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, None)
    with pytest.raises(NotSupportedError, match="publishing requires TAI_PUBLIC_BASE_URL to be set") as refused:
        await get_publishing()
    assert refused.value.extra == {"code": "publishing-not-configured"}
