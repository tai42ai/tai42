"""The stored jq library: its files' texts and the attachments' functions, built once, single-flight, for every use.

The held library is dropped by the evictions that reach its directory.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.ownership import EVERYONE, OwnedRecord
from tai42_contract.states.ownership import JqLibraryFileOwnership, StateOwnership, StateTemplateOwnership
from tai42_contract.template import TemplateEviction
from tai42_kit.time_testing import poll_until_blocking
from tai42_kit.utils.data.jq_errors import JqCompileError, JqLibraryError
from tai42_kit.utils.data.jq_library import JqLibrary
from tai42_kit.utils.data.jq_library_provider import bound_view, pinned
from tai42_kit.utils.data.jq_library_testing import provider_bound
from tai42_kit.utils.data.jq_util import compile_check, run_jq_first

from tai42_skeleton.jq_library import StoredJqLibrary
from tai42_skeleton.jq_library.holder import build_held_library, library_texts
from tai42_skeleton.jq_library.places import template_name, uploaded_file_key
from tai42_skeleton.jq_library.sources import LibrarySources
from tai42_skeleton.jq_library.store import JqLibraryFile
from tai42_skeleton.states.service.functions import AttachedPrograms, StoredAttachedPrograms
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template.reads import template_reads

from .._fakes.lock_seeing_its_waiters import LockSeeingItsWaiters
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.served_references import no_media_of_this_deployment, unread_served_media
from .._fakes.stored_use import EveryStoredIdUsable
from ..template._manager_fixtures import _InMemoryStorage, _no_holders, _none_held_alone

_FILES = {
    "jq-library/files/base.jq": "def base: 5;",
    "jq-library/files/math.jq": "def double: base * 2;",
    "jq-library/state-templates/words.jq": 'def shout: "loud " + (base | tostring);',
    "other/unrelated.txt": "x",
}


_LIBRARY_FILES = ("jq-library/files/base.jq", "jq-library/files/math.jq", "jq-library/state-templates/words.jq")


_ATTACHED = StoredAttachedPrograms(
    AttachedPrograms(
        state="counts",
        template="counter",
        path=("tally",),
        parameters={},
        declarations={},
        programs={"at_least": ".n >= $params.n"},
        owner="deployment",
    ),
    StateOwnership(owner="deployment"),
)


class _Stored:
    """A resource manager over an in-memory store whose evictions reach the holder, as the app wires them.

    Every stored file is the deployment's, but one ``ownership`` names by its id and one of ``unrecorded``, which no
    record is of. ``attached`` is what the holder reads as the stored attachments.
    """

    def __init__(self, items: dict[str, str]) -> None:
        registry = StorageRegistry()
        self.store = _InMemoryStorage(items)
        registry.register_storage(lambda: self.store)  # type: ignore[arg-type]
        self.attached: list[StoredAttachedPrograms] = []
        self.ownership: dict[str, OwnedRecord] = {}
        self.unrecorded: set[str] = set()
        self.holder = StoredJqLibrary(lambda: self.manager, self._sources)
        self.manager = ResourceManager(
            registry.provider,
            on_evicted=self.holder.evicted,
            held_templates=_no_holders,
            held_alone=_none_held_alone,
            stored_uses=EveryStoredIdUsable,
            deployment_media_id=no_media_of_this_deployment,
            load_served_media=unread_served_media,
        )

    async def _sources(self) -> LibrarySources:
        files: dict[str, JqLibraryFile] = {}
        templates: dict[str, StateTemplateOwnership] = {}
        for file_id in sorted((self.store.items.keys() | self.ownership.keys()) - self.unrecorded):
            owned = self.ownership.get(file_id, JqLibraryFileOwnership(owner="deployment")).model_dump()
            if (key := uploaded_file_key(file_id)) is not None:
                files[file_id] = JqLibraryFile(**owned, key=key, source="")
            elif template_name(file_id) is not None:
                templates[file_id] = StateTemplateOwnership(**owned)
        return LibrarySources(files, templates, self.attached)

    async def run(self, program: str, owner: str = "deployment", **variables: Any) -> Any:
        """What ``program`` gives of ``null`` in ``owner``'s view."""
        async with bound_view(owner):
            return await run_jq_first(program, None, variables=variables)

    def loads_of(self, path: str) -> int:
        return self.store.calls.count(("load", path))


@pytest.fixture(autouse=True)
def _one_view(ownership_gate_off: None) -> None:
    """Access control off, unless a test turns it on."""


@pytest.fixture
def stored() -> Iterator[_Stored]:
    stored = _Stored(dict(_FILES))
    with provider_bound(stored.holder):
        yield stored


async def test_the_library_is_loaded_once(stored: _Stored) -> None:
    first = await stored.holder.current()
    assert await stored.holder.current() is first
    assert first.files == (
        "jq-library/files/base.jq",
        "jq-library/files/math.jq",
        "jq-library/state-templates/words.jq",
    )
    assert await stored.run("shout") == "loud 5"
    assert [stored.loads_of(path) for path in _LIBRARY_FILES] == [1, 1, 1]


async def test_with_access_control_off_every_owner_s_view_is_the_deployment_s(stored: _Stored) -> None:
    stored.ownership["jq-library/files/base.jq"] = JqLibraryFileOwnership(owner="alice")

    views = [await stored.holder.view_of(owner) for owner in ("alice", "bob", None)]

    assert len({view.digest for view in views}) == 1
    assert _names(views[0]) == {"base", "double", "shout"}


async def test_concurrent_callers_share_one_load(stored: _Stored) -> None:
    release = stored.store.hold("jq-library/files/base.jq")
    callers = [asyncio.ensure_future(stored.holder.current()) for _ in range(3)]
    await stored.store.until_in_flight(1)
    release.set()
    libraries = await asyncio.gather(*callers)
    assert libraries[0] is libraries[1] is libraries[2]
    assert stored.loads_of("jq-library/files/base.jq") == 1


async def test_a_changed_file_under_the_directory_is_seen_by_the_next_call(stored: _Stored) -> None:
    assert await stored.run("double") == 10
    await stored.manager.upload_template("jq-library/files/base.jq", "def base: 7;")
    assert await stored.run("double") == 14


async def test_a_new_file_under_the_directory_is_seen_by_the_next_call(stored: _Stored) -> None:
    await stored.holder.current()
    await stored.manager.upload_template("jq-library/files/more.jq", "def triple: base * 3;")
    assert await stored.run("triple") == 15


@pytest.mark.parametrize(
    "eviction",
    [
        pytest.param(TemplateEviction(path=None), id="everything"),
        pytest.param(TemplateEviction(path="jq-library", prefix=True), id="the-directory"),
        pytest.param(TemplateEviction(path="jq-library/files", prefix=True), id="the-uploaded-files"),
        pytest.param(TemplateEviction(path="jq-library/state-templates/words.jq"), id="a-template-file"),
        pytest.param(TemplateEviction(path="jq-library/files/deeper", prefix=True), id="a-directory-inside"),
    ],
)
async def test_an_eviction_reaching_the_library_drops_its_texts(stored: _Stored, eviction: TemplateEviction) -> None:
    await stored.holder.current()
    stored.holder.evicted(eviction)
    await stored.holder.current()
    assert [stored.loads_of(path) for path in _LIBRARY_FILES] == [2, 2, 2]


@pytest.mark.parametrize(
    "eviction",
    [
        pytest.param(TemplateEviction(path="other/unrelated.txt"), id="another-template"),
        pytest.param(TemplateEviction(path="other", prefix=True), id="another-directory"),
        pytest.param(TemplateEviction(path="jq-library-other/a.jq"), id="a-sibling-sharing-the-name-start"),
    ],
)
async def test_an_eviction_elsewhere_keeps_the_library(stored: _Stored, eviction: TemplateEviction) -> None:
    first = await stored.holder.current()
    stored.holder.evicted(eviction)
    assert await stored.holder.current() is first


async def test_an_eviction_during_a_load_keeps_that_load_from_being_held(stored: _Stored) -> None:
    release = stored.store.hold("jq-library/files/base.jq")
    loading = asyncio.ensure_future(stored.holder.current())
    await stored.store.until_in_flight(1)
    stored.holder.evicted(TemplateEviction(path="jq-library/files/math.jq"))
    release.set()
    await loading
    await stored.holder.current()
    assert stored.loads_of("jq-library/files/base.jq") == 2


async def test_an_eviction_from_another_thread_as_a_load_lands_keeps_that_load_from_being_held(
    stored: _Stored,
) -> None:
    holder = stored.holder
    lock = LockSeeingItsWaiters()
    evictor = threading.Thread(target=holder.evicted, args=(TemplateEviction(path="jq-library/files/math.jq"),))

    class _EvictedAsTheLoadStopsWatching(list[list[TemplateEviction]]):
        """The load's watch list: the eviction arrives on another thread the moment the first load stops watching.

        It has arrived once it landed or waits on the holder's lock.
        """

        def remove(self, value: list[TemplateEviction]) -> None:
            super().remove(value)
            if evictor.ident is None:
                evictor.start()
                poll_until_blocking(lambda: evictor.ident in lock.waiting or not evictor.is_alive())

    holder._lock = lock  # type: ignore[assignment]
    holder._watching = _EvictedAsTheLoadStopsWatching()
    await holder.current()
    poll_until_blocking(lambda: not evictor.is_alive())
    await holder.current()
    assert stored.loads_of("jq-library/files/base.jq") == 2


async def test_a_refused_read_is_held_and_raised_until_an_eviction_reaches_it(stored: _Stored) -> None:
    stored.store.failures["jq-library/files/math.jq"] = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    with pytest.raises(JqLibraryError, match=r"^jq library file 'jq-library/files/math\.jq' is not UTF-8 text$"):
        await stored.holder.current()
    with pytest.raises(JqLibraryError, match=r"^jq library file 'jq-library/files/math\.jq' is not UTF-8 text$"):
        await stored.run(".")
    assert stored.loads_of("jq-library/files/math.jq") == 1
    del stored.store.failures["jq-library/files/math.jq"]
    await stored.manager.upload_template("jq-library/files/math.jq", "def double: base * 2;")
    assert await stored.run("double") == 10


async def test_a_file_that_is_not_utf8_text_refuses_the_library_naming_it(stored: _Stored) -> None:
    stored.store.items["jq-library/files/binary.jq"] = ""
    stored.store.failures["jq-library/files/binary.jq"] = UnicodeDecodeError(
        "utf-8", b"\xff", 0, 1, "invalid start byte"
    )
    with pytest.raises(JqLibraryError) as excinfo:
        await stored.holder.current()
    assert str(excinfo.value) == "jq library file 'jq-library/files/binary.jq' is not UTF-8 text"


async def test_a_file_that_is_not_a_jq_file_is_refused_by_name(stored: _Stored) -> None:
    stored.store.items["jq-library/files/notes.md"] = "notes"
    with pytest.raises(JqLibraryError) as excinfo:
        await stored.holder.current()
    assert str(excinfo.value) == (
        "jq library directory 'jq-library' holds files that are not .jq files: ['jq-library/files/notes.md']"
    )


async def test_a_composition_records_the_sources_of_the_reached_files_only(stored: _Stored) -> None:
    with template_reads() as reads:
        await stored.run("shout")
    assert reads == {"jq-library/files/base.jq", "jq-library/state-templates/words.jq"}


async def test_a_composition_reaching_no_file_records_none(stored: _Stored) -> None:
    with template_reads() as reads:
        await stored.run("1")
    assert reads == set()
    assert stored.loads_of("jq-library/files/base.jq") == 1


async def test_with_no_storage_provider_the_library_holds_the_attachments_alone() -> None:
    manager = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=_no_holders,
        held_alone=_none_held_alone,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
    )
    attached: list[StoredAttachedPrograms] = []

    async def sources() -> LibrarySources:
        return LibrarySources({}, {}, attached)

    empty = await StoredJqLibrary(lambda: manager, sources).current()
    assert (empty.defs, empty.files) == ((), ())
    with pytest.raises(JqCompileError, match="a library function's value"):
        empty.compose("$tjq__counts__counter__declarations", "")
    attached.append(_ATTACHED)
    library = await StoredJqLibrary(lambda: manager, sources).current()
    assert library.defines("tjq_counts__counter__at_least", 1)


async def test_an_attached_program_runs_as_a_function_of_the_library_over_the_states_it_is_handed(
    stored: _Stored,
) -> None:
    stored.attached = [_ATTACHED]
    states = {"counts": {"tally": {"n": 4}}}
    assert await stored.run("tjq_counts__counter__at_least({n: 3})", states=states) is True
    assert await stored.run("tjq_counts__counter__at_least({n: 5})", states=states) is False


async def test_two_attachments_making_one_function_refuse_the_library_naming_both(stored: _Stored) -> None:
    stored.attached = [
        dataclasses.replace(_ATTACHED, programs=dataclasses.replace(_ATTACHED.programs, state="a-b")),
        dataclasses.replace(_ATTACHED, programs=dataclasses.replace(_ATTACHED.programs, state="a_b")),
    ]
    with pytest.raises(JqLibraryError, match=r"template 'counter' on state 'a-b' .*template 'counter' on state 'a_b'"):
        await stored.holder.current()


async def test_with_nothing_stored_there_is_no_library() -> None:
    stored = _Stored({"other/unrelated.txt": "x"})
    library = await stored.holder.current()
    assert (library.defs, library.files) == ((), ())


# --------------------------------------------------------------------------- #
# A stored file that is no plain jq                                            #
# --------------------------------------------------------------------------- #
_UNREAD_IN_A_DEF = 'def words: {% include "other/words.txt" %};\ndef plain: 7;'
_UNREAD_WHOLE = '{% include "other/defs.jq" %}\ndef words: 1;'


@pytest.mark.parametrize("text", [_UNREAD_IN_A_DEF, _UNREAD_WHOLE], ids=["in-a-def", "between-the-defs"])
async def test_a_stored_file_that_is_no_plain_jq_fails_only_the_programs_that_call_it(
    stored: _Stored, text: str
) -> None:
    stored.store.items["jq-library/files/words.jq"] = text

    assert await stored.run("double") == 10
    assert await stored.run("1") == 1
    async with bound_view("deployment"):
        await compile_check(".a")
    with pytest.raises(JqCompileError, match="words/0"):
        await stored.run("words")


async def test_the_other_defs_of_a_file_with_one_that_is_no_plain_jq_run(stored: _Stored) -> None:
    stored.store.items["jq-library/files/words.jq"] = _UNREAD_IN_A_DEF

    assert await stored.run("plain") == 7
    with pytest.raises(JqCompileError, match=r"^calls words/0 of jq library file 'jq-library/files/words\.jq', which"):
        await stored.run("words")


async def test_a_file_that_is_no_run_of_defs_is_named_in_the_log_as_the_library_loads(
    stored: _Stored, caplog: pytest.LogCaptureFixture
) -> None:
    stored.store.items["jq-library/files/words.jq"] = _UNREAD_WHOLE

    await stored.holder.current()

    assert [record.getMessage() for record in caplog.records if "words.jq" in record.getMessage()] == [
        "jq library file 'jq-library/files/words.jq' is not a run of top-level defs: "
        "an unexpected '{' (expected 'def'); its functions are not defined until it is written again"
    ]


async def test_a_def_named_like_a_template_program_is_refused_naming_its_file(stored: _Stored) -> None:
    stored.store.items["jq-library/files/clash.jq"] = "def tjq_x: 1;"
    with pytest.raises(JqLibraryError, match=r"jq library def tjq_x/0 in 'jq-library/files/clash\.jq'"):
        await stored.holder.current()


async def test_a_candidate_applies_new_and_dropped_files_over_the_stored_ones(stored: _Stored) -> None:
    held = await stored.holder.current()
    after = ("jq-library/files/base.jq", "jq-library/files/triple.jq", "jq-library/state-templates/words.jq")
    texts = await library_texts(stored.manager, after, {"jq-library/files/triple.jq": "def triple: base * 3;"})
    candidate = await build_held_library(texts, dict.fromkeys(after, JqLibraryFileOwnership(owner="deployment")), [])
    assert candidate.files == after
    with pinned(candidate):
        assert await run_jq_first("triple", None) == 15
    assert await stored.holder.current() is held
    assert "jq-library/files/triple.jq" not in stored.store.items


# --------------------------------------------------------------------------- #
# Whose view a def is in                                                       #
# --------------------------------------------------------------------------- #
@pytest.fixture
def owned(stored: _Stored, monkeypatch: pytest.MonkeyPatch) -> _Stored:
    """Access control on: ``alice`` owns ``mine.jq``, the deployment every other file."""
    set_ownership_gate(monkeypatch, enable=True)
    stored.store.items["jq-library/files/mine.jq"] = "def mine: base + 1;"
    return stored


def _names(view: JqLibrary) -> set[str]:
    return {name for name in view.by_name if view.defines(name, 0)}


_DEPLOYMENT_DEFS = {"base", "double", "shout"}


@pytest.mark.parametrize(
    ("ownership", "seen_by"),
    [
        pytest.param({}, {"alice"}, id="private"),
        pytest.param({"visibility": "shared", "shared_with": ["bob"]}, {"alice", "bob"}, id="shared-with-one"),
        pytest.param(
            {"visibility": "shared", "shared_with": EVERYONE}, {"alice", "bob", "carol"}, id="shared-with-everyone"
        ),
        pytest.param({"enabled": False, "visibility": "shared", "shared_with": EVERYONE}, set(), id="disabled"),
    ],
)
async def test_a_file_s_defs_are_in_the_views_of_those_who_may_use_it(
    owned: _Stored, ownership: dict[str, Any], seen_by: set[str]
) -> None:
    owned.ownership["jq-library/files/mine.jq"] = JqLibraryFileOwnership.model_validate({"owner": "alice", **ownership})

    for owner in ("alice", "bob", "carol"):
        assert _names(await owned.holder.view_of(owner)) == _DEPLOYMENT_DEFS | ({"mine"} if owner in seen_by else set())


async def test_a_def_s_calls_are_read_in_its_owner_s_view(owned: _Stored) -> None:
    owned.store.items["jq-library/files/hidden.jq"] = "def hidden: 40;"
    owned.store.items["jq-library/files/mine.jq"] = "def mine: hidden + 2;"
    owned.ownership["jq-library/files/hidden.jq"] = JqLibraryFileOwnership(owner="alice")
    owned.ownership["jq-library/files/mine.jq"] = JqLibraryFileOwnership(
        owner="alice", visibility="shared", shared_with=["bob"]
    )

    assert await owned.run("mine", "bob") == 42
    with pytest.raises(JqCompileError, match="hidden/0"):
        await owned.run("hidden", "bob")


async def test_an_attachment_s_functions_are_in_the_views_of_those_who_may_use_its_state(owned: _Stored) -> None:
    owned.attached = [dataclasses.replace(_ATTACHED, state_ownership=StateOwnership(owner="alice"))]

    function = "tjq_counts__counter__at_least"
    assert (await owned.holder.view_of("alice")).defines(function, 1)
    assert not (await owned.holder.view_of("bob")).defines(function, 1)


async def test_with_access_control_on_a_view_of_no_principal_is_refused(owned: _Stored) -> None:
    with pytest.raises(RuntimeError, match="none is named"):
        await owned.holder.view_of(None)


async def test_a_stored_object_no_record_is_of_is_no_file_of_the_library(stored: _Stored) -> None:
    stored.unrecorded.add("jq-library/files/math.jq")

    assert (await stored.holder.current()).files == (
        "jq-library/files/base.jq",
        "jq-library/state-templates/words.jq",
    )


async def test_a_record_whose_file_is_not_stored_defines_nothing_and_is_named_in_the_log(
    stored: _Stored, caplog: pytest.LogCaptureFixture
) -> None:
    stored.ownership["jq-library/files/gone.jq"] = JqLibraryFileOwnership(owner="deployment")

    assert "jq-library/files/gone.jq" not in (await stored.holder.current()).files
    assert [record.getMessage() for record in caplog.records if "gone.jq" in record.getMessage()] == [
        "jq library file 'jq-library/files/gone.jq' is not stored; it defines nothing until it is written again"
    ]
