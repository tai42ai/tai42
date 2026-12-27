"""The stored jq library: its files' texts and the attachments' functions, built once, single-flight, for every use.

The held library is dropped by the evictions that reach its directory.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
from collections.abc import Iterator

import pytest
from tai42_contract.template import TemplateEviction
from tai42_kit.time_testing import poll_until_blocking
from tai42_kit.utils.data.jq_errors import JqCompileError, JqLibraryError
from tai42_kit.utils.data.jq_library import (
    NO_LIBRARY,
    JqLibraryProvider,
    bind_library_provider,
    pinned,
)
from tai42_kit.utils.data.jq_util import compile_check, run_jq_first

from tai42_skeleton.jq_library import StoredJqLibrary
from tai42_skeleton.jq_library.holder import build_held_library, library_texts
from tai42_skeleton.states.service.functions import AttachedPrograms
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template.reads import template_reads

from .._fakes.lock_seeing_its_waiters import LockSeeingItsWaiters
from .._fakes.stored_use import EveryStoredIdUsable
from ..template._manager_fixtures import _InMemoryStorage, _no_holders

_FILES = {
    "jq-library/files/base.jq": "def base: 5;",
    "jq-library/files/math.jq": "def double: base * 2;",
    "jq-library/state-templates/words.jq": 'def shout: "loud " + (base | tostring);',
    "other/unrelated.txt": "x",
}


_LIBRARY_FILES = ("jq-library/files/base.jq", "jq-library/files/math.jq", "jq-library/state-templates/words.jq")


_ATTACHED = AttachedPrograms(
    state="counts",
    template="counter",
    path=("tally",),
    parameters={},
    declarations={},
    programs={"at_least": ".n >= $params.n"},
)


class _Stored:
    """A resource manager over an in-memory store whose evictions reach the holder, as the app wires them.

    ``attached`` is what the holder reads as the stored attachments.
    """

    def __init__(self, items: dict[str, str]) -> None:
        registry = StorageRegistry()
        self.store = _InMemoryStorage(items)
        registry.register_storage(lambda: self.store)  # type: ignore[arg-type]
        self.attached: list[AttachedPrograms] = []
        self.holder = StoredJqLibrary(lambda: self.manager, self._attached_programs)
        self.manager = ResourceManager(
            registry.provider,
            on_evicted=self.holder.evicted,
            held_templates=_no_holders,
            stored_uses=EveryStoredIdUsable,
        )

    async def _attached_programs(self) -> list[AttachedPrograms]:
        return self.attached

    def loads_of(self, path: str) -> int:
        return self.store.calls.count(("load", path))


@pytest.fixture
def stored() -> Iterator[_Stored]:
    stored = _Stored(dict(_FILES))
    replaced: JqLibraryProvider = bind_library_provider(stored.holder)
    yield stored
    bind_library_provider(replaced)


async def test_the_library_is_loaded_once(stored: _Stored) -> None:
    first = await stored.holder.current()
    assert await stored.holder.current() is first
    assert first.files == (
        "jq-library/files/base.jq",
        "jq-library/files/math.jq",
        "jq-library/state-templates/words.jq",
    )
    assert await run_jq_first("shout", None) == "loud 5"
    assert [stored.loads_of(path) for path in _LIBRARY_FILES] == [1, 1, 1]


async def test_concurrent_callers_share_one_load(stored: _Stored) -> None:
    release = stored.store.hold("jq-library/files/base.jq")
    callers = [asyncio.ensure_future(stored.holder.current()) for _ in range(3)]
    await stored.store.until_in_flight(1)
    release.set()
    libraries = await asyncio.gather(*callers)
    assert libraries[0] is libraries[1] is libraries[2]
    assert stored.loads_of("jq-library/files/base.jq") == 1


async def test_a_changed_file_under_the_directory_is_seen_by_the_next_call(stored: _Stored) -> None:
    assert await run_jq_first("double", None) == 10
    await stored.manager.upload_template("jq-library/files/base.jq", "def base: 7;")
    assert await run_jq_first("double", None) == 14


async def test_a_new_file_under_the_directory_is_seen_by_the_next_call(stored: _Stored) -> None:
    await stored.holder.current()
    await stored.manager.upload_template("jq-library/files/more.jq", "def triple: base * 3;")
    assert await run_jq_first("triple", None) == 15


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
        await run_jq_first(".", None)
    assert stored.loads_of("jq-library/files/math.jq") == 1
    del stored.store.failures["jq-library/files/math.jq"]
    await stored.manager.upload_template("jq-library/files/math.jq", "def double: base * 2;")
    assert await run_jq_first("double", None) == 10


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
        await run_jq_first("shout", None)
    assert reads == {"jq-library/files/base.jq", "jq-library/state-templates/words.jq"}


async def test_a_composition_reaching_no_file_records_none(stored: _Stored) -> None:
    with template_reads() as reads:
        await run_jq_first(".a", {"a": 1})
    assert reads == set()
    assert stored.loads_of("jq-library/files/base.jq") == 1


async def test_with_no_storage_provider_the_library_holds_the_attachments_alone() -> None:
    manager = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=_no_holders,
        stored_uses=EveryStoredIdUsable,
    )
    attached: list[AttachedPrograms] = []

    async def attached_programs() -> list[AttachedPrograms]:
        return attached

    assert await StoredJqLibrary(lambda: manager, attached_programs).current() is NO_LIBRARY
    attached.append(_ATTACHED)
    library = await StoredJqLibrary(lambda: manager, attached_programs).current()
    assert library.defines("tjq_counts__counter__at_least", 1)


async def test_an_attached_program_runs_as_a_function_of_the_library_over_the_states_it_is_handed(
    stored: _Stored,
) -> None:
    stored.attached = [_ATTACHED]
    states = {"counts": {"tally": {"n": 4}}}
    variables = {"states": states}
    assert await run_jq_first("tjq_counts__counter__at_least({n: 3})", None, variables=variables) is True
    assert await run_jq_first("tjq_counts__counter__at_least({n: 5})", None, variables=variables) is False


async def test_two_attachments_making_one_function_refuse_the_library_naming_both(stored: _Stored) -> None:
    stored.attached = [
        dataclasses.replace(_ATTACHED, state="a-b"),
        dataclasses.replace(_ATTACHED, state="a_b"),
    ]
    with pytest.raises(JqLibraryError, match=r"template 'counter' on state 'a-b' .*template 'counter' on state 'a_b'"):
        await stored.holder.current()


async def test_with_nothing_stored_there_is_no_library() -> None:
    stored = _Stored({"other/unrelated.txt": "x"})
    assert await stored.holder.current() is NO_LIBRARY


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

    assert await run_jq_first("double", None) == 10
    assert await run_jq_first(".a", {"a": 1}) == 1
    await compile_check(".a")
    with pytest.raises(JqCompileError, match="words/0"):
        await run_jq_first("words", None)


async def test_the_other_defs_of_a_file_with_one_that_is_no_plain_jq_run(stored: _Stored) -> None:
    stored.store.items["jq-library/files/words.jq"] = _UNREAD_IN_A_DEF

    assert await run_jq_first("plain", None) == 7
    with pytest.raises(JqCompileError, match=r"^calls words/0 of jq library file 'jq-library/files/words\.jq', which"):
        await run_jq_first("words", None)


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
    texts = await library_texts(
        stored.manager, {"jq-library/files/math.jq": None, "jq-library/files/triple.jq": "def triple: base * 3;"}
    )
    candidate = await build_held_library(texts, [])
    assert candidate.files == (
        "jq-library/files/base.jq",
        "jq-library/files/triple.jq",
        "jq-library/state-templates/words.jq",
    )
    with pinned(candidate):
        assert await run_jq_first("triple", None) == 15
    assert await stored.holder.current() is held
    assert "jq-library/files/triple.jq" not in stored.store.items
