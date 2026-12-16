"""The stored jq library: loaded once, single-flight, dropped by the evictions that reach it, its reads recorded."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator

import pytest

pytest.importorskip("jq")

from tai42_contract.template import TemplateEviction
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import (
    NO_LIBRARY,
    JqLibraryProvider,
    bind_library_provider,
    compose_prelude,
    pinned,
)
from tai42_kit.utils.data.jq_util import run_jq_first

from tai42_skeleton.jq_library import StoredJqLibrary, library_candidate
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.template.reads import template_reads

from ..template._manager_fixtures import _InMemoryStorage, _no_holders, _no_write_refusals

_FILES = {
    "jq-library/files/base.jq": "def base: 5;",
    "jq-library/files/math.jq": "def double: base * 2;",
    "jq-library/state-templates/words.jq": 'def shout: "{% include "parts/mark.txt" %}" + (base | tostring);',
    "parts/mark.txt": "loud ",
    "other/unrelated.txt": "x",
}


class _Stored:
    """A resource manager over an in-memory store whose evictions reach the holder, as the app wires them."""

    def __init__(self, items: dict[str, str]) -> None:
        registry = StorageRegistry()
        self.store = _InMemoryStorage(items)
        registry.register_storage(lambda: self.store)  # type: ignore[arg-type]
        self.holder = StoredJqLibrary(lambda: self.manager)
        self.manager = ResourceManager(
            registry.provider,
            on_evicted=self.holder.evicted,
            held_templates=_no_holders,
            write_refused_by=_no_write_refusals,
        )

    def loads_of(self, path: str) -> int:
        return self.store.loads.count(path)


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


async def test_a_changed_include_target_outside_the_directory_is_seen_by_the_next_call(stored: _Stored) -> None:
    assert await run_jq_first("shout", None) == "loud 5"
    await stored.manager.upload_template("parts/mark.txt", "quiet ")
    assert await run_jq_first("shout", None) == "quiet 5"


@pytest.mark.parametrize(
    "eviction",
    [
        pytest.param(TemplateEviction(path=None), id="everything"),
        pytest.param(TemplateEviction(path="jq-library", prefix=True), id="the-directory"),
        pytest.param(TemplateEviction(path="jq-library/files", prefix=True), id="the-uploaded-files"),
        pytest.param(TemplateEviction(path="jq-library/state-templates/words.jq"), id="a-template-file"),
        pytest.param(TemplateEviction(path="jq-library/files/deeper", prefix=True), id="a-directory-inside"),
        pytest.param(TemplateEviction(path="parts", prefix=True), id="the-include-targets-directory"),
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


async def test_an_eviction_from_another_thread_as_a_load_lands_keeps_that_load_from_being_held(
    stored: _Stored,
) -> None:
    holder = stored.holder
    evictor = threading.Thread(target=holder.evicted, args=(TemplateEviction(path="jq-library/files/math.jq"),))

    class _EvictedAsTheLoadStopsWatching(list[list[TemplateEviction]]):
        """The load's watch list: the eviction arrives on another thread the moment the first load stops watching."""

        def remove(self, value: list[TemplateEviction]) -> None:
            super().remove(value)
            if evictor.ident is None:
                evictor.start()
                evictor.join(timeout=0.5)

    holder._watching = _EvictedAsTheLoadStopsWatching()
    first = await holder.current()
    evictor.join()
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


async def test_a_file_that_does_not_render_is_refused_naming_it(stored: _Stored) -> None:
    stored.store.items["jq-library/files/broken.jq"] = "def broken: {% if %};"
    with pytest.raises(JqLibraryError, match=r"^jq library file 'jq-library/files/broken.jq' does not render: "):
        await stored.holder.current()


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


async def test_a_load_inside_a_callers_reads_block_records_nothing_of_the_library(stored: _Stored) -> None:
    with template_reads() as reads:
        await compose_prelude(".a", "")
    assert reads == set()
    assert stored.loads_of("jq-library/files/base.jq") == 1


async def test_with_no_storage_provider_there_is_no_library() -> None:
    manager = ResourceManager(
        None, on_evicted=lambda _eviction: None, held_templates=_no_holders, write_refused_by=_no_write_refusals
    )
    assert await StoredJqLibrary(lambda: manager).current() is NO_LIBRARY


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


async def test_a_candidate_renders_a_new_text_as_a_template(stored: _Stored) -> None:
    candidate = await library_candidate(
        stored.manager, {"jq-library/files/mark.jq": 'def mark: "{% include "parts/mark.txt" %}";'}
    )
    with pinned(candidate):
        assert await run_jq_first("mark", None) == "loud "


async def test_a_candidate_that_breaks_the_library_is_refused_naming_the_file(stored: _Stored) -> None:
    with pytest.raises(JqLibraryError, match=r"jq library file 'jq-library/state-templates/words\.jq'"):
        await library_candidate(stored.manager, {"jq-library/files/base.jq": None})
