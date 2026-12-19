"""The stored jq library: its files' texts loaded once, single-flight, and rendered at every use as its principal.

The held texts are dropped by the evictions that reach them; the built library is shared by the uses whose renders
are equal.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator, Mapping
from typing import Any

import pytest

pytest.importorskip("jq")

from tai42_contract.template import TemplatedText, TemplateEviction
from tai42_kit.compute import compute_pool
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking
from tai42_kit.utils.data import jq_library as kit_jq_library
from tai42_kit.utils.data.jq_errors import JqLibraryError, JqLibraryProofTimeoutError
from tai42_kit.utils.data.jq_library import (
    NO_LIBRARY,
    JqLibrary,
    JqLibraryProvider,
    bind_library_provider,
    compose_prelude,
    library_proof_id,
    pinned,
)
from tai42_kit.utils.data.jq_util import run_jq_first

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus import WorkerBus
from tai42_skeleton.jq_library import StoredJqLibrary, library_candidate, library_texts
from tai42_skeleton.jq_library import holder as holder_module
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template.reads import template_reads

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_stored_file
from .._fakes.lock_seeing_its_waiters import LockSeeingItsWaiters
from .._fakes.stored_use import EveryStoredIdUsable
from ..template._manager_fixtures import _held_through_no_store, _InMemoryStorage, _no_holders, _no_write_referee
from .conftest import GatedLibrary

_FILES = {
    "jq-library/files/base.jq": "def base: 5;",
    "jq-library/files/math.jq": "def double: base * 2;",
    "jq-library/state-templates/words.jq": 'def shout: "{% include "parts/mark.txt" %}" + (base | tostring);',
    "parts/mark.txt": "loud ",
    "other/unrelated.txt": "x",
}


_LIBRARY_FILES = ("jq-library/files/base.jq", "jq-library/files/math.jq", "jq-library/state-templates/words.jq")


class _Stored:
    """A resource manager over an in-memory store whose evictions reach the holder, as the app wires them.

    The holder proves on a busless bus, the whole fleet in this process.
    """

    def __init__(self, items: dict[str, str]) -> None:
        registry = StorageRegistry()
        self.store = _InMemoryStorage(items)
        registry.register_storage(lambda: self.store)  # type: ignore[arg-type]
        self.bus = WorkerBus.local()
        self.holder = self.another_holder()
        self.manager = ResourceManager(
            registry.provider,
            on_evicted=self.holder.evicted,
            held_templates=_no_holders,
            held_through_store=_held_through_no_store,
            write_referee=_no_write_referee,
            stored_uses=EveryStoredIdUsable,
        )

    def another_holder(self) -> StoredJqLibrary:
        """A holder over this store and bus, as another process of the fleet holds one."""
        return StoredJqLibrary(lambda: self.manager, lambda: self.bus)

    def loads_of(self, path: str) -> int:
        return self.store.calls.count(("load", path))


class _CountingPool:
    """The compute pool the kit's library proof runs its compiles on, counting them.

    The first ``timeouts`` compiles run past their budget; every other one runs in the real pool.
    """

    def __init__(self, real: object, timeouts: int) -> None:
        self._real = real
        self.timeouts = timeouts
        self.compiles = 0

    async def run(self, fn: object, /, *args: object, timeout: float | None = None) -> object:
        self.compiles += 1
        if self.compiles <= self.timeouts:
            raise TimeoutError("the job ran past its budget")
        return await self._real.run(fn, *args, timeout=timeout)  # type: ignore[attr-defined]


def _count_compiles(monkeypatch: pytest.MonkeyPatch, *, timeouts: int = 0) -> _CountingPool:
    pool = _CountingPool(compute_pool(), timeouts)
    monkeypatch.setattr(kit_jq_library, "compute_pool", lambda: pool)
    return pool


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


async def test_a_changed_include_target_outside_the_directory_is_seen_by_the_next_call(stored: _Stored) -> None:
    assert await run_jq_first("shout", None) == "loud 5"
    await stored.manager.upload_template("parts/mark.txt", "quiet ")
    assert await run_jq_first("shout", None) == "quiet 5"
    assert stored.loads_of("jq-library/state-templates/words.jq") == 1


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
        pytest.param(TemplateEviction(path="parts", prefix=True), id="the-include-targets-directory"),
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


async def test_a_file_that_does_not_render_refuses_each_use_and_the_next_use_after_its_include_is_stored_renders(
    stored: _Stored,
) -> None:
    stored.store.items["jq-library/files/mark.jq"] = 'def mark: "{% include "parts/later.txt" %}";'
    for _ in range(2):
        with pytest.raises(JqLibraryError, match=r"^jq library file 'jq-library/files/mark\.jq' does not render: "):
            await stored.holder.current()
    await stored.manager.upload_template("parts/later.txt", "now")
    assert await run_jq_first("mark", None) == "now"
    assert stored.loads_of("jq-library/files/mark.jq") == 1


async def test_of_files_that_do_not_render_the_refusal_names_the_first_by_file_id(stored: _Stored) -> None:
    stored.store.items["jq-library/files/z.jq"] = 'def z: "{% include "parts/missing-z.txt" %}";'
    stored.store.items["jq-library/files/a.jq"] = 'def a: "{% include "parts/missing-a.txt" %}";'
    with pytest.raises(JqLibraryError, match=r"^jq library file 'jq-library/files/a\.jq' does not render: "):
        await stored.holder.current()


async def test_of_renders_failing_otherwise_the_first_failure_by_file_id_propagates_as_itself() -> None:
    async def render(text: TemplatedText) -> str:
        raise LookupError(text.content)

    with pytest.raises(LookupError, match=r"^a$"):
        await holder_module._rendered({"jq-library/files/a.jq": "a", "jq-library/files/z.jq": "z"}, render)


async def test_the_renders_of_the_files_run_at_once() -> None:
    texts = {f"jq-library/files/f{index}.jq": f"def f{index}: 1;" for index in range(3)}
    barrier = asyncio.Barrier(len(texts))

    async def render(text: TemplatedText) -> str:
        try:
            await asyncio.wait_for(barrier.wait(), WAIT_TIMEOUT_S)
        except TimeoutError:
            # Breaking the barrier fails the renders after this one at once, not each at the bound.
            await barrier.abort()
            raise
        return text.content or ""

    assert await holder_module._rendered(texts, render) == texts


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
        await compose_prelude("shout", "")
    assert reads == {"jq-library/files/base.jq", "jq-library/state-templates/words.jq", "parts/mark.txt"}


async def test_a_composition_reaching_no_file_records_only_what_the_renders_read(stored: _Stored) -> None:
    with template_reads() as reads:
        await compose_prelude(".a", "")
    assert reads == {"parts/mark.txt"}
    assert stored.loads_of("jq-library/files/base.jq") == 1


async def test_with_no_storage_provider_there_is_no_library() -> None:
    manager = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=_no_holders,
        held_through_store=_held_through_no_store,
        write_referee=_no_write_referee,
        stored_uses=EveryStoredIdUsable,
    )
    assert await StoredJqLibrary(lambda: manager, WorkerBus.local).current() is NO_LIBRARY


async def test_with_nothing_stored_there_is_no_library() -> None:
    stored = _Stored({"other/unrelated.txt": "x"})
    assert await stored.holder.current() is NO_LIBRARY


async def test_a_def_named_like_a_template_program_is_refused_naming_its_file(stored: _Stored) -> None:
    stored.store.items["jq-library/files/clash.jq"] = "def tjq_x: 1;"
    with pytest.raises(JqLibraryError, match=r"jq library def tjq_x/0 in 'jq-library/files/clash\.jq'"):
        await stored.holder.current()


async def test_a_candidate_applies_new_and_dropped_files_over_the_stored_ones(stored: _Stored) -> None:
    held = await stored.holder.current()
    texts = await library_texts(
        stored.manager, {"jq-library/files/math.jq": None, "jq-library/files/triple.jq": "def triple: base * 3;"}
    )
    candidate = await library_candidate(stored.manager, texts, stored.bus)
    assert candidate.files == (
        "jq-library/files/base.jq",
        "jq-library/files/triple.jq",
        "jq-library/state-templates/words.jq",
    )
    with pinned(candidate):
        assert await run_jq_first("triple", None) == 15
    assert await stored.holder.current() is held
    assert "jq-library/files/triple.jq" not in stored.store.items


async def test_a_candidate_renders_a_new_text_including_a_stored_text(stored: _Stored) -> None:
    texts = await library_texts(
        stored.manager, {"jq-library/files/mark.jq": 'def mark: "{% include "parts/mark.txt" %}";'}
    )
    candidate = await library_candidate(stored.manager, texts, stored.bus)
    with pinned(candidate):
        assert await run_jq_first("mark", None) == "loud "


async def test_a_candidate_that_breaks_the_library_is_refused_naming_the_file(stored: _Stored) -> None:
    with pytest.raises(JqLibraryError, match=r"jq library file 'jq-library/state-templates/words\.jq'"):
        await library_candidate(
            stored.manager, await library_texts(stored.manager, {"jq-library/files/base.jq": None}), stored.bus
        )


# --------------------------------------------------------------------------- #
# the proof, once per library text across the fleet                           #
# --------------------------------------------------------------------------- #
async def test_a_load_whose_proof_ran_out_of_budget_is_not_held(
    stored: _Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _count_compiles(monkeypatch, timeouts=1)
    with pytest.raises(JqLibraryProofTimeoutError, match=r"ran past .*s \(JQ_TIMEOUT_SECONDS\); its worker was killed"):
        await stored.holder.current()
    library = await stored.holder.current()
    assert pool.compiles == 2
    with pinned(library):
        assert await run_jq_first("double", None) == 10


async def test_a_library_the_fleet_already_proved_is_not_compiled_again(
    stored: _Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _count_compiles(monkeypatch)
    first = await stored.holder.current()
    second = await stored.another_holder().current()
    assert pool.compiles == 1
    assert second.digest == first.digest


async def test_holders_loading_at_once_prove_a_library_once(stored: _Stored, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = _count_compiles(monkeypatch)
    libraries = await asyncio.gather(*(stored.another_holder().current() for _ in range(5)))
    assert pool.compiles == 1
    assert len({library.digest for library in libraries}) == 1


async def test_the_proof_of_a_written_candidate_is_remembered_for_the_reload(
    stored: _Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    await stored.holder.current()
    pool = _count_compiles(monkeypatch)
    text = "def base: 7;"
    texts = await library_texts(stored.manager, {"jq-library/files/base.jq": text})
    candidate = await library_candidate(stored.manager, texts, stored.bus)
    assert pool.compiles == 1
    await stored.manager.upload_template("jq-library/files/base.jq", text)
    reloaded = await stored.holder.current()
    assert pool.compiles == 1
    assert reloaded.digest == candidate.digest
    assert await run_jq_first("double", None) == 14


async def test_a_library_unlike_the_remembered_proof_is_proved_and_remembered(
    stored: _Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    await stored.bus.share_value("jq-library:proof", "another proof")
    pool = _count_compiles(monkeypatch)
    library = await stored.holder.current()
    assert pool.compiles == 1
    assert await stored.bus.shared_value("jq-library:proof") == library_proof_id(library)


async def test_uses_whose_renders_are_equal_share_one_library_and_a_differing_render_builds_another(
    stored: _Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _count_compiles(monkeypatch)
    first = await stored.holder.current()
    assert await stored.holder.current() is first
    assert pool.compiles == 1
    await stored.manager.upload_template("parts/mark.txt", "quiet ")
    second = await stored.holder.current()
    assert second is not first
    assert pool.compiles == 2
    await stored.manager.upload_template("parts/mark.txt", "loud ")
    assert await stored.holder.current() is first
    assert pool.compiles == 2


_MARK_INCLUDE = '{% include "parts/mark.txt" %}'


def _rendered_bytes(mark: str) -> int:
    """The UTF-8 bytes of the library files' texts rendered with ``mark`` as the included text."""
    return sum(len(_FILES[file_id].replace(_MARK_INCLUDE, mark).encode()) for file_id in _LIBRARY_FILES)


def _count_builds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The rendered text of the state template file at each build the holder starts, in order."""
    builds: list[str] = []
    real = holder_module.build_library

    def _counting(files: Mapping[str, str], **kwargs: Any) -> JqLibrary:
        builds.append(files["jq-library/state-templates/words.jq"])
        return real(files, **kwargs)

    monkeypatch.setattr(holder_module, "build_library", _counting)
    return builds


def _bound_built_to(monkeypatch: pytest.MonkeyPatch, source_bytes: int) -> None:
    monkeypatch.setenv("JQ_COMPILED_CACHE_SOURCE_BYTES", str(source_bytes))
    reset_all_settings()


async def _use_with_mark(stored: _Stored, mark: str) -> JqLibrary:
    await stored.manager.upload_template("parts/mark.txt", mark)
    return await stored.holder.current()


async def test_the_built_libraries_hold_at_most_the_bound_in_bytes_of_rendered_source_the_least_recent_dropped(
    stored: _Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks = ("loud ", "soft ", "calm ")
    _bound_built_to(monkeypatch, _rendered_bytes(marks[0]) * 2)
    builds = _count_builds(monkeypatch)
    for mark in ("loud ", "soft ", "loud ", "calm ", "loud ", "soft "):
        await _use_with_mark(stored, mark)
    assert [build.split('"')[1] for build in builds] == ["loud ", "soft ", "calm ", "soft "]


async def test_a_library_larger_than_the_bound_is_held_alone(stored: _Stored, monkeypatch: pytest.MonkeyPatch) -> None:
    _bound_built_to(monkeypatch, 1)
    builds = _count_builds(monkeypatch)
    first = await _use_with_mark(stored, "loud ")
    assert await stored.holder.current() is first
    second = await _use_with_mark(stored, "soft ")
    assert await stored.holder.current() is second
    assert await _use_with_mark(stored, "loud ") is not first
    assert [build.split('"')[1] for build in builds] == ["loud ", "soft ", "loud "]


async def test_a_memoized_refusal_is_dropped_by_its_weight_as_a_library_is(
    stored: _Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusing = '";\n.a | .b #'
    _bound_built_to(monkeypatch, max(_rendered_bytes(refusing), _rendered_bytes("loud ")))
    builds = _count_builds(monkeypatch)
    for _ in range(2):
        with pytest.raises(JqLibraryError, match=r"jq-library/state-templates/words\.jq"):
            await _use_with_mark(stored, refusing)
    await _use_with_mark(stored, "loud ")
    with pytest.raises(JqLibraryError, match=r"jq-library/state-templates/words\.jq"):
        await _use_with_mark(stored, refusing)
    assert len(builds) == 3


async def test_a_refused_library_is_not_remembered(stored: _Stored) -> None:
    stored.store.items["jq-library/files/broken.jq"] = "def broken: missing_function;"
    with pytest.raises(JqLibraryError, match=r"jq-library/files/broken\.jq"):
        await stored.holder.current()
    assert await stored.bus.shared_value("jq-library:proof") is None


# --------------------------------------------------------------------------- #
# each use renders the files as its acting principal                          #
# --------------------------------------------------------------------------- #
_INCLUDING = "jq-library/files/x.jq"
_PRIVATE = "a/secret"
_INCLUDING_TEXT = 'def x: "{% include "a/secret" %}";'


async def test_a_file_including_a_private_text_composes_for_its_maker_alone_until_it_is_shared(
    gated_library: GatedLibrary,
) -> None:
    gated_library.store_library_file(_INCLUDING, _INCLUDING_TEXT)
    stage_stored_file(gated_library.records, _PRIVATE, "hidden", owner="a")
    with bound_caller_identity("a"):
        assert await run_jq_first("x", None) == "hidden"
    with bound_caller_identity("b"):
        with pytest.raises(
            JqLibraryError, match=r"^jq library file 'jq-library/files/x\.jq' does not render: .*a/secret"
        ):
            await run_jq_first("x", None)
        with pytest.raises(JqLibraryError, match=r"^jq library file 'jq-library/files/x\.jq' does not render: "):
            await run_jq_first(".", None)
    gated_library.records.own(_PRIVATE, "a", visibility="shared", shared_with="*")
    with bound_caller_identity("b"):
        assert await run_jq_first("x", None) == "hidden"
    assert gated_library.loads_of(_INCLUDING) == 1


async def test_a_candidate_file_whose_include_its_writer_cannot_read_is_refused_naming_it(
    gated_library: GatedLibrary,
) -> None:
    stage_stored_file(gated_library.records, _PRIVATE, "hidden", owner="a")
    with (
        bound_caller_identity("b"),
        pytest.raises(JqLibraryError, match=r"^jq library file 'jq-library/files/x\.jq' does not render: "),
    ):
        await library_candidate(instance.app._resource_manager, {_INCLUDING: _INCLUDING_TEXT}, instance.app.bus)
