"""The names map: which fields of its data each jq program reads, read once per text in a compute worker.

One map per process, held by the program's text, the jq library in use, the sources it is read over and the variables
bound, so a program under a new library is read anew. It holds field names, never data. Reading compiles, runs and
checks nothing.
"""

import hashlib
import threading
from collections.abc import Sequence
from typing import Final

from cachetools import LRUCache

from tai42_kit.utils.data.jq_errors import JqCompileError
from tai42_kit.utils.data.jq_library import JqLibrary
from tai42_kit.utils.data.jq_library_provider import current_library, pinned
from tai42_kit.utils.data.jq_reads import ReadSet
from tai42_kit.utils.data.jq_reads.program import parse_with_defs
from tai42_kit.utils.data.jq_util import run_with_library
from tai42_kit.utils.data.jq_worker import calls_nothing_defines

__all__ = ["read_names", "read_names_job"]

_MAX_TEXTS: Final = 32_000
"""The texts held, the least recently used dropped first; one takes a few hundred bytes."""

type _Key = tuple[str, str, tuple[str, ...] | None, tuple[str, ...]]
"""The digest of the text, the digest of the library, the fields and the variables."""

_names: Final[LRUCache[_Key, ReadSet]] = LRUCache(maxsize=_MAX_TEXTS)
# Read and written by every event loop's thread.
_names_lock: Final = threading.Lock()


async def read_names(
    texts: Sequence[str], *, fields: Sequence[str] | None, variables: Sequence[str], timeout: float | None = None
) -> list[ReadSet]:
    """What each jq program of ``texts`` reads, in order, with the library functions it reaches.

    ``fields`` are the fields of the ``.`` that are each a source of their own, or ``None`` where the ``.`` is one
    document; ``variables`` are the names bound. The texts the map lacks are read in one job, bounded by ``timeout``
    seconds (``JQ_TIMEOUT_SECONDS`` by default), past which
    :class:`~tai42_kit.utils.data.jq_errors.JqBudgetExceededError` raises. A program the reader cannot follow, one that
    calls a function neither the library nor jq defines, and one the library refuses reads every source whole and
    says why (:attr:`~tai42_kit.utils.data.jq_reads.ReadSet.fallback_reason`).
    """
    library = await current_library()
    sources = tuple(fields) if fields is not None else None
    bound = tuple(sorted(variables))
    keys: dict[str, _Key] = {text: (_digest(text), library.digest, sources, bound) for text in texts}
    with _names_lock:
        found = {text: reads for text, key in keys.items() if (reads := _names.get(key)) is not None}
    missing = [text for text in keys if text not in found]
    if missing:
        with pinned(library):
            read = await run_with_library(read_names_job, missing, sources, timeout=timeout)
        found.update(zip(missing, read, strict=True))
        with _names_lock:
            _names.update({keys[text]: found[text] for text in missing})
    return [found[text] for text in texts]


def read_names_job(library: JqLibrary, texts: Sequence[str], fields: Sequence[str] | None) -> list[ReadSet]:
    """:func:`read_names` in a worker: what each of ``texts`` reads, with the functions of ``library`` it reaches."""
    return [_read(library, text, fields) for text in texts]


def _read(library: JqLibrary, text: str, fields: Sequence[str] | None) -> ReadSet:
    undefined = calls_nothing_defines(library, text)
    if undefined:
        named = ", ".join(sorted(undefined))
        return ReadSet.whole(f"calls {named}, which no library or template defines", fields=fields)
    try:
        composition = library.compose(text, "")
    except JqCompileError as exc:
        return ReadSet.whole(str(exc), fields=fields)
    return parse_with_defs(text, [definition.read for definition in composition.defs]).analyse(fields)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
