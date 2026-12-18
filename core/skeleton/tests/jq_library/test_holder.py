"""The stored jq library: its files read as jq text, loaded once, single-flight.

The library is dropped by the evictions that reach it.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator

import pytest

pytest.importorskip("jq")

from tai42_contract.template import TemplateEviction
from tai42_kit.compute import compute_pool
from tai42_kit.time_testing import poll_until_blocking
from tai42_kit.utils.data import jq_library as kit_jq_library
from tai42_kit.utils.data.jq_errors import JqLibraryError, JqLibraryProofTimeoutError
from tai42_kit.utils.data.jq_library import (
    NO_LIBRARY,
    JqLibraryProvider,
    bind_library_provider,
    compose_prelude,
    library_proof_id,
    pinned,
)
from tai42_kit.utils.data.jq_util import run_jq_first

from tai42_skeleton.app.bus import WorkerBus
from tai42_skeleton.jq_library import StoredJqLibrary, library_candidate
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template.reads import template_reads

from .._fakes.stored_use import EveryStoredIdUsable
from ..template._manager_fixtures import _InMemoryStorage, _no_holders, _no_write_refusals

_FILES = {
    "jq-library/files/base.jq": "def base: 5;",
    "jq-library/files/math.jq": "def double: base * 2;",
    "jq-library/state-templates/words.jq": 'def shout: "loud " + (base | tostring);',
    "other/unrelated.txt": "x",
}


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
            write_refused_by=_no_write_refusals,
            stored_uses=EveryStoredIdUsable,
        )

    def another_holder(self) -> StoredJqLibrary:
        """A holder over this store and bus, as another process of the fleet holds one."""
        return StoredJqLibrary(lambda: self.manager, lambda: self.bus)

    def loads_of(self, path: str) -> int:
        return self.store.loads.count(path)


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
    assert [
        stored.loads_of(path)
        for path in ("jq-library/files/base.jq", "jq-library/files/math.jq", "jq-library/state-templates/words.jq")
    ] == [1, 1, 1]
    assert await run_jq_first("shout", None) == "loud 5"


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
async def test_an_eviction_reaching_the_library_drops_it(stored: _Stored, eviction: TemplateEviction) -> None:
    first = await stored.holder.current()
    stored.holder.evicted(eviction)
    assert await stored.holder.current() is not first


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
    first = await loading
    assert await stored.holder.current() is not first


class _LockSeeingItsWaiters:
    """A lock that keeps the threads blocked taking it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.waiting: set[int] = set()

    def __enter__(self) -> None:
        self.waiting.add(threading.get_ident())
        self._lock.acquire()
        self.waiting.discard(threading.get_ident())

    def __exit__(self, *_: object) -> None:
        self._lock.release()


async def test_an_eviction_from_another_thread_as_a_load_lands_keeps_that_load_from_being_held(
    stored: _Stored,
) -> None:
    holder = stored.holder
    lock = _LockSeeingItsWaiters()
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
    first = await holder.current()
    poll_until_blocking(lambda: not evictor.is_alive())
    assert await holder.current() is not first


async def test_a_failed_load_is_held_and_raised_until_an_eviction_reaches_it(stored: _Stored) -> None:
    stored.store.items["jq-library/files/math.jq"] = "def double: base * 2;\n.not_a_def"
    with pytest.raises(
        JqLibraryError, match=r"jq library file 'jq-library/files/math\.jq' is not a run of top-level defs"
    ):
        await stored.holder.current()
    with pytest.raises(JqLibraryError, match=r"jq-library/files/math\.jq"):
        await run_jq_first(".", None)
    assert stored.loads_of("jq-library/files/math.jq") == 1
    await stored.manager.upload_template("jq-library/files/math.jq", "def double: base * 2;")
    assert await run_jq_first("double", None) == 10


async def test_a_file_holding_a_template_include_is_jq_that_does_not_compile_and_reads_nothing(
    stored: _Stored,
) -> None:
    stored.store.items["parts/mark.txt"] = "loud "
    stored.store.items["jq-library/files/mark.jq"] = 'def mark: "{% include "parts/mark.txt" %}";'
    with pytest.raises(JqLibraryError, match=r"jq-library/files/mark\.jq"):
        await stored.holder.current()
    assert stored.loads_of("parts/mark.txt") == 0


async def test_a_file_that_is_not_utf8_text_refuses_the_library_naming_it(stored: _Stored) -> None:
    stored.store.items["jq-library/files/binary.jq"] = ""
    stored.store.failures["jq-library/files/binary.jq"] = UnicodeDecodeError(
        "utf-8", b"\xff", 0, 1, "invalid start byte"
    )
    with pytest.raises(JqLibraryError) as excinfo:
        await stored.holder.current()
    assert str(excinfo.value) == "jq library file 'jq-library/files/binary.jq' is not UTF-8 text"


async def test_a_file_whose_jq_comment_opens_like_a_template_comment_builds(stored: _Stored) -> None:
    stored.store.items["jq-library/files/commented.jq"] = (
        "# {# a jq comment, opened as a template comment is\ndef commented: 3;"
    )
    assert await run_jq_first("commented", None) == 3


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
    assert reads == {"jq-library/files/base.jq", "jq-library/state-templates/words.jq"}


async def test_a_load_inside_a_callers_reads_block_records_nothing_of_the_library(stored: _Stored) -> None:
    with template_reads() as reads:
        await compose_prelude(".a", "")
    assert reads == set()
    assert stored.loads_of("jq-library/files/base.jq") == 1


async def test_with_no_storage_provider_there_is_no_library() -> None:
    manager = ResourceManager(
        None,
        on_evicted=lambda _eviction: None,
        held_templates=_no_holders,
        write_refused_by=_no_write_refusals,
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
    candidate = await library_candidate(
        stored.manager,
        {"jq-library/files/math.jq": None, "jq-library/files/triple.jq": "def triple: base * 3;"},
        stored.bus,
    )
    assert candidate.files == (
        "jq-library/files/base.jq",
        "jq-library/files/triple.jq",
        "jq-library/state-templates/words.jq",
    )
    with pinned(candidate):
        assert await run_jq_first("triple", None) == 15
    assert await stored.holder.current() is held
    assert "jq-library/files/triple.jq" not in stored.store.items


async def test_a_candidate_takes_a_new_text_as_it_is(stored: _Stored) -> None:
    candidate = await library_candidate(
        stored.manager, {"jq-library/files/mark.jq": 'def mark: "{{ x }}";'}, stored.bus
    )
    with pinned(candidate):
        assert await run_jq_first("mark", None) == "{{ x }}"


async def test_a_candidate_that_breaks_the_library_is_refused_naming_the_file(stored: _Stored) -> None:
    with pytest.raises(JqLibraryError, match=r"jq library file 'jq-library/state-templates/words\.jq'"):
        await library_candidate(stored.manager, {"jq-library/files/base.jq": None}, stored.bus)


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
    candidate = await library_candidate(stored.manager, {"jq-library/files/base.jq": text}, stored.bus)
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


async def test_a_refused_library_is_not_remembered(stored: _Stored) -> None:
    stored.store.items["jq-library/files/broken.jq"] = "def broken: missing_function;"
    with pytest.raises(JqLibraryError, match=r"jq-library/files/broken\.jq"):
        await stored.holder.current()
    assert await stored.bus.shared_value("jq-library:proof") is None
