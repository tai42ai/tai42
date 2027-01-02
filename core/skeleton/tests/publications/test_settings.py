"""A publication's settings: what a create and a save write, what each setting is refused for, and a session's reach."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.publications import PublicationSettings

from tai42_skeleton.authz.execution import RunsAsWriteError
from tai42_skeleton.interactions.asker_context import session_asker
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.operations.publications.create import create_publication
from tai42_skeleton.operations.publications.settings_write import save_publication_settings, sent_settings
from tai42_skeleton.publications import kinds
from tai42_skeleton.publications.settings_store import PublicationSettingsRow, publication_settings_store
from tai42_skeleton.publications.store import publication_store
from tai42_skeleton.sessions import tool_reach
from tai42_skeleton.tools.held_names import HeldNames

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.calling_session import CallingTemplate, CallingTurn, stub_calling_template
from .._fakes.publications_pg import FakePublicationsPg
from .._fakes.sandbox_profiles import profile_of, stand_profiles
from ._making_world import stand_making_world
from ._pages import PagesKind

pytestmark = pytest.mark.usefixtures("publications_pg")

_DEFAULTS = PublicationSettings()


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """``alice`` acting, with her sandbox profile ``large`` and ``bob``'s ``his``."""
    stand_making_world(monkeypatch)
    stand_profiles(monkeypatch, profile_of("large", owner="alice"), profile_of("his", owner="bob"))
    with bound_caller_identity("alice"):
        yield


@pytest.fixture
def pages() -> Iterator[PagesKind]:
    """The page kind ``pages`` registered, the registry empty again after the test."""
    kind = PagesKind()
    kinds.register_page_kind(kind)
    yield kind
    kinds.reset_page_kind_registry()


@pytest.fixture
def calling(monkeypatch: pytest.MonkeyPatch) -> CallingTemplate:
    """The calling session's template over four registered tools; ``hers`` is no tool ``alice`` may use."""

    class _Tools:
        async def get_tools(self) -> dict[str, object]:
            return dict.fromkeys(["files_read", "files_write", "notes", "hers"], SimpleNamespace(meta=None))

    async def admitted(_app: object, names: Iterable[str], _held: HeldNames | None) -> set[str]:
        return set(names) - {"hers"}

    monkeypatch.setattr(tool_reach, "tai42_app", SimpleNamespace(tools=_Tools()))
    monkeypatch.setattr(tool_reach, "tools_in_reach", admitted)
    return stub_calling_template(monkeypatch, ["files_*"], version=3)


async def _row(name: str) -> PublicationSettingsRow:
    record = await publication_store().get(name)
    return await publication_settings_store().get(record.document_id)


async def _runs_as(name: str) -> tuple[str | None, str | None]:
    ownership = (await publication_store().get(name)).ownership
    return ownership.runs_as, ownership.runs_as_fingerprint


async def _transferred(name: str) -> None:
    """The publication ``name`` as a transfer leaves it: its tools run as nobody."""
    ownership = (await publication_store().get(name)).ownership
    emptied = ownership.rewritten({"runs_as": None, "runs_as_fingerprint": None})
    await publication_store().set_ownership(name, emptied)


# -- the row -----------------------------------------------------------------


async def test_a_create_giving_no_setting_writes_no_row_and_reads_with_the_defaults(
    publications_pg: FakePublicationsPg,
) -> None:
    made = await create_publication("notes", "files")
    assert publications_pg.settings == {}
    assert made.settings == _DEFAULTS
    assert await _row("notes") == PublicationSettingsRow()


async def test_a_create_giving_settings_writes_them(publications_pg: FakePublicationsPg) -> None:
    made = await create_publication(
        "board", "app", tools=["notes"], domain="Board.Example.org", sandbox_profile="large"
    )
    assert made.settings == PublicationSettings(tools=["notes"], domain="board.example.org", sandbox_profile="large")
    assert (await _row("board")).settings == made.settings
    assert len(publications_pg.settings) == 1


async def test_a_save_leaving_only_defaults_removes_the_row_and_the_next_writes_it_again(
    publications_pg: FakePublicationsPg,
) -> None:
    await create_publication("notes", "files", tools=["notes"])
    await save_publication_settings("notes", tools=[])
    assert publications_pg.settings == {}
    await save_publication_settings("notes", tools=["files_read"])
    assert (await _row("notes")).settings.tools == ["files_read"]


async def test_a_save_writes_what_it_gives_and_leaves_the_rest() -> None:
    await create_publication(
        "board", "app", tools=["notes"], runs_as="alice-bot", domain="board.example.org", sandbox_profile="large"
    )
    saved = await save_publication_settings("board", tools=["files_read", "notes"])

    assert saved.model_dump() == {
        "tools": ["files_read", "notes"],
        "runs_as": "alice-bot",
        "domain": "board.example.org",
        "sandbox_profile": "large",
        "target": None,
    }
    assert (await _row("board")).settings.domain == "board.example.org"
    assert await _runs_as("board") == ("alice-bot", "print-a")


async def test_null_takes_the_domain_and_the_sandbox_profile_off() -> None:
    await create_publication("board", "app", tools=["notes"], domain="board.example.org", sandbox_profile="large")
    await save_publication_settings("board", domain=None, sandbox_profile=None)
    assert (await _row("board")).settings == PublicationSettings(tools=["notes"])


async def test_tools_are_a_whole_list_and_null_is_refused() -> None:
    await create_publication("notes", "files", tools=["notes"])
    nothing: Any = None
    with pytest.raises(BadRequestError, match="tools"):
        await save_publication_settings("notes", tools=nothing)
    assert (await _row("notes")).settings.tools == ["notes"]


async def test_a_save_writes_no_version_and_leaves_the_test_token() -> None:
    await create_publication("board", "app")
    record = await publication_store().get("board")
    token = "t" * 32
    async with publication_settings_store().held(record.document_id) as held:
        await held.put(PublicationSettingsRow(test_token=token))

    await save_publication_settings("board", tools=["notes"])

    assert await _row("board") == PublicationSettingsRow(PublicationSettings(tools=["notes"]), token)
    assert [version.version for version in await publication_store().versions("board")] == [1]


async def test_a_save_of_a_publication_out_of_reach_is_refused() -> None:
    with bound_caller_identity("bob"):
        await create_publication("his-notes", "files")
    for name in ("his-notes", "nowhere"):
        with pytest.raises(RecordOutOfReachError):
            await save_publication_settings(name, tools=["notes"])


# -- what the tools run as ---------------------------------------------------


@pytest.mark.parametrize("given", [{}, {"runs_as": None}])
async def test_a_create_naming_no_key_stores_the_owner_s_account_with_its_anchor(given: dict[str, Any]) -> None:
    made = await create_publication("notes", "files", **given)
    assert made.runs_as == "alice"
    assert await _runs_as("notes") == ("alice", "anchor-a")


async def test_a_create_naming_a_key_of_the_owner_s_stores_it_with_its_fingerprint() -> None:
    await create_publication("notes", "files", runs_as="alice-bot")
    assert await _runs_as("notes") == ("alice-bot", "print-a")


async def test_a_save_sets_a_key_and_null_goes_back_to_the_account() -> None:
    await create_publication("notes", "files")
    assert (await save_publication_settings("notes", runs_as="alice-bot")).runs_as == "alice-bot"
    assert await _runs_as("notes") == ("alice-bot", "print-a")
    assert (await save_publication_settings("notes", runs_as=None)).runs_as == "alice"
    assert await _runs_as("notes") == ("alice", "anchor-a")


async def test_a_save_leaving_it_out_leaves_what_a_transfer_emptied() -> None:
    await create_publication("notes", "files")
    await _transferred("notes")
    assert (await save_publication_settings("notes", tools=["notes"])).runs_as is None
    assert await _runs_as("notes") == (None, None)


async def test_an_account_named_as_the_key_is_refused() -> None:
    await create_publication("notes", "files", runs_as="alice-bot")
    with pytest.raises(BadRequestError, match="is an account, not an api key"):
        await save_publication_settings("notes", runs_as="alice")
    assert await _runs_as("notes") == ("alice-bot", "print-a")


async def test_a_key_the_owner_does_not_hold_is_refused(publications_pg: FakePublicationsPg) -> None:
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        await create_publication("notes", "files", runs_as="bob-bot")
    assert publications_pg.documents == []
    await create_publication("notes", "files")
    with pytest.raises(RunsAsWriteError):
        await save_publication_settings("notes", runs_as="bob-bot")


async def test_a_save_whose_row_is_refused_leaves_what_the_tools_run_as() -> None:
    await create_publication("first", "files", domain="www.example.org")
    await create_publication("notes", "files")
    with pytest.raises(ConflictError, match=r"^www\.example\.org is the custom domain of another publication\.$"):
        await save_publication_settings("notes", runs_as="alice-bot", domain="www.example.org")
    assert await _runs_as("notes") == ("alice", "anchor-a")
    assert await _row("notes") == PublicationSettingsRow()


# -- the custom domain -------------------------------------------------------


@pytest.mark.parametrize(
    ("domain", "words"),
    [
        ("not a host", "not a host is not a host name."),
        ("tai.example.net", "tai.example.net is the platform's own address."),
        *(
            (host, f"{host} is the publish domain or under it; a custom domain is a domain of your own.")
            for host in ("pages.example.net", "other.pages.example.net")
        ),
    ],
)
async def test_a_domain_no_publication_may_take_is_refused_in_its_words(domain: str, words: str) -> None:
    await create_publication("notes", "files", domain="www.example.org")
    with pytest.raises(BadRequestError) as refused:
        await save_publication_settings("notes", domain=domain)
    assert str(refused.value) == words
    assert (await _row("notes")).settings.domain == "www.example.org"


async def test_a_create_with_another_publication_s_domain_makes_nothing() -> None:
    await create_publication("first", "files", domain="www.example.org")
    with pytest.raises(ConflictError, match="is the custom domain of another publication") as refused:
        await create_publication("notes", "files", domain="www.example.org")
    assert refused.value.extra == {"field": "domain"}
    assert [record.name for record in await publication_store().list()] == ["first"]


# -- the settings of one kind ------------------------------------------------


async def test_a_sandbox_profile_is_an_app_s_alone_and_one_the_owner_may_use() -> None:
    await create_publication("notes", "files")
    await create_publication("board", "app")
    with pytest.raises(BadRequestError, match=r"^a files publication takes no sandbox profile$"):
        await save_publication_settings("notes", sandbox_profile="large")
    with pytest.raises(BadRequestError, match=r"^sandbox_profile his is not yours or does not exist$") as refused:
        await save_publication_settings("board", sandbox_profile="his")
    assert refused.value.extra == {"field": "sandbox_profile"}


async def test_a_target_is_a_page_kind_s_alone() -> None:
    await create_publication("notes", "files")
    with pytest.raises(BadRequestError, match=r"^a files publication takes no target$"):
        await save_publication_settings("notes", target="one")


async def test_a_page_kind_s_target_is_checked_by_the_kind_for_the_owner(pages: PagesKind) -> None:
    await create_publication("my-page", "pages", target="one")
    pages.checked.clear()
    for target in (None, "two"):
        with pytest.raises(BadRequestError, match=f"^no page of yours has the id {target}$") as refused:
            await save_publication_settings("my-page", target=target)
        assert refused.value.extra == {"field": "target"}
    await save_publication_settings("my-page", target="one")
    assert pages.checked == [(None, "alice"), ("two", "alice"), ("one", "alice")]
    await save_publication_settings("my-page", tools=["notes"])
    assert len(pages.checked) == 3


# -- the save's body ---------------------------------------------------------


def test_a_field_left_out_of_the_body_is_told_from_null() -> None:
    sent = sent_settings({"domain": None, "tools": ["notes"]})
    assert sent.model_fields_set == {"domain", "tools"}
    assert sent_settings({}).model_fields_set == set()


@pytest.mark.parametrize("field", ["start", "port"])
def test_what_a_publish_gives_is_refused_as_a_setting(field: str) -> None:
    with pytest.raises(BadRequestError, match=r"^the start command and the port are given at the publish$"):
        sent_settings({field: None})


def test_a_field_that_is_no_setting_is_refused() -> None:
    with pytest.raises(BadRequestError, match=r"^invalid publication settings: Extra inputs are not permitted$"):
        sent_settings({"colour": "red"})


# -- from inside a session ---------------------------------------------------


@pytest.mark.parametrize("calling_tools", [["files_read", "notes"], ["files_*", "n*"], "all-readable"])
async def test_a_session_adds_a_tool_it_can_call(calling: CallingTemplate, calling_tools: Any) -> None:
    calling.tools = calling_tools
    await create_publication("notes", "files", runs_as="alice-bot")
    with session_asker(CallingTurn()):
        await save_publication_settings("notes", tools=["files_read", "notes"])
    assert (await _row("notes")).settings.tools == ["files_read", "notes"]
    assert await _runs_as("notes") == ("alice-bot", "print-a")


@pytest.mark.parametrize("beyond", ["notes", "hers", "unknown", "files_*"])
async def test_a_session_adding_a_tool_it_cannot_call_is_refused(calling: CallingTemplate, beyond: str) -> None:
    await create_publication("notes", "files")
    words = f"tool {beyond} is not in the calling session's reach"
    with session_asker(CallingTurn()):
        with pytest.raises(BadRequestError) as refused:
            await save_publication_settings("notes", tools=["files_read", beyond])
        assert str(refused.value) == words
        with pytest.raises(BadRequestError) as refused:
            await create_publication("more", "files", tools=[beyond])
        assert str(refused.value) == words
    assert await _row("notes") == PublicationSettingsRow()


@pytest.mark.usefixtures("calling")
async def test_a_session_keeps_a_tool_beyond_it_that_the_publication_lists_already() -> None:
    await create_publication("notes", "files", tools=["notes", "hers"])
    with session_asker(CallingTurn()):
        await save_publication_settings("notes", tools=["notes", "hers", "files_read"])
    assert (await _row("notes")).settings.tools == ["notes", "hers", "files_read"]


async def test_outside_a_session_no_reach_is_asked(calling: CallingTemplate) -> None:
    await create_publication("notes", "files", tools=["hers"])
    await save_publication_settings("notes", tools=["unknown"])
    assert (await _row("notes")).settings.tools == ["unknown"]
    assert calling.reads == []


@pytest.mark.parametrize("write", [create_publication, save_publication_settings])
def test_the_description_says_how_tools_are_sent_and_as_whom_they_run(write: Any) -> None:
    assert (
        "Send tools as the whole list; a setting left out stays as it is. Inside a session, a tool you add must be one "
        "this session can call. Visitors of the page call the tools as the owner: as runs_as, a key of the owner's, "
        "or as the owner's account."
    ) in " ".join(write.__doc__.split())
