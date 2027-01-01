"""The write exclusion every config write holds from its first store read through its persist.

The exclusion is two holds, taken in this order: the process-wide config-write lock, then the
config store's exclusive write span; a write hands it, on the yielded :class:`WriteSpan`, the
holds it takes inside it, each under a name, released first. A write that builds the config it
stores releases the exclusion itself, right after its persist (:meth:`WriteSpan.release`), so
another writer never waits for what follows the persist on this process; any other write persists
as the last statement inside it, so its exit is the first step after the persist. The release
makes every release — the write's holds, innermost first, then the store's span, then the
lock — whatever an earlier one raised. A release that raises is ERROR-logged under its name.
Once the write persisted it is a failed release of a write that landed: recorded on the
yielded :class:`WriteSpan`, and the write goes on to its broadcast tail. After the body
raised with its holds unreleased, the body's own error propagates, so the caller reads the error of
the write it made. A cancellation a release held (its ``__context__``) is re-raised after the log
instead, so a cancelled writer stays cancelled.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from tai42_kit.utils.error_text import named_error_text

from tai42_skeleton.app.reload_gate import hold_recorded, hold_recorded_blocking

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from contextlib import AbstractAsyncContextManager, AbstractContextManager
    from types import TracebackType

    from tai42_kit.process_lock import ProcessLock

logger = logging.getLogger(__name__)

_LOCK_NAME: Final = "the config-write lock"
_SPAN_NAME: Final = "the store's write span"


class _NamedRelease[Held]:
    """``acquisition`` whose release, when it raises an error of its own, is recorded on ``failures`` under ``name``.

    An error the release raises that is not the one already leaving the block is recorded and
    not raised, so the releases outside it still run and the block's own outcome goes on.
    """

    def __init__(
        self, name: str, acquisition: AbstractAsyncContextManager[Held], failures: list[tuple[str, Exception]]
    ) -> None:
        self._name = name
        self._acquisition = acquisition
        self._failures = failures

    async def __aenter__(self) -> Held:
        return await self._acquisition.__aenter__()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> bool:
        try:
            return bool(await self._acquisition.__aexit__(exc_type, exc, tb))
        except Exception as error:
            if error is exc:
                raise
            self._failures.append((self._name, error))
            return False


@dataclass
class WriteSpan:
    """What the write exclusion reports to the write it covers once it is released, and the holds it releases.

    ``release_error`` names each release that failed after the write persisted, in release order,
    as ``<name>: <ErrorType>: <message>`` joined by ``; ``; ``None`` when every one released.
    """

    # The loop the holds were taken on; each is released on it.
    _loop: asyncio.AbstractEventLoop = field(repr=False)
    release_error: str | None = None
    # The lock, then the store's span, then the write's own holds.
    _holds: AsyncExitStack = field(default_factory=AsyncExitStack, repr=False)
    _failures: list[tuple[str, Exception]] = field(default_factory=list, repr=False)

    async def hold[Held](self, name: str, acquisition: AbstractAsyncContextManager[Held]) -> Held:
        """Enter ``acquisition`` as the hold ``name``, released before every one entered earlier."""
        return await self._holds.enter_async_context(_NamedRelease(name, acquisition, self._failures))

    async def release(self) -> None:
        """Release every hold now, the write having persisted; the exclusion's exit then releases nothing.

        Awaited from any loop. A failed release is logged and recorded as at the exit.
        """
        from tai42_skeleton.app.lifecycle.state import run_on_serving_loop

        await run_on_serving_loop(self._loop, self._holds.pop_all().aclose)
        if (held := self._report(completed=True, cancelled=False)) is not None:
            raise held

    def _report(self, *, completed: bool, cancelled: bool) -> asyncio.CancelledError | None:
        """Log every failed release and, where the write ``completed``, record them; the cancellation one held."""
        failures = list(self._failures)
        self._failures.clear()
        held = next(
            (error.__context__ for _name, error in failures if isinstance(error.__context__, asyncio.CancelledError)),
            None,
        )
        for name, error in failures:
            _log_release_failure(name, error, completed=completed, cancelled=cancelled or held is not None)
        if completed and failures:
            self.release_error = "; ".join(f"{name}: {named_error_text(error)}" for name, error in failures)
        return held


@asynccontextmanager
async def write_exclusion(lock: ProcessLock, span: AbstractContextManager[None]) -> AsyncIterator[WriteSpan]:
    """Hold ``lock``, then the store's exclusive write ``span``, each with the caller recorded as waiting.

    Yields the :class:`WriteSpan` the release outcome is recorded on; the holds the body enters
    through its :meth:`WriteSpan.hold` are released at the exit, before ``span``. An error entering
    either hold, an error of the body, and a ``BaseException`` leaving a release propagate
    unchanged. Every release that raises an ``Exception`` is logged at ERROR with its traceback
    and its name; then, where the body completed, a cancellation one held is re-raised, else the
    failures are recorded as :attr:`WriteSpan.release_error` and the exclusion returns normally.
    """
    record = WriteSpan(asyncio.get_running_loop())
    completed = False
    cancelled = False
    try:
        async with record._holds:
            party, _held = await record.hold(_LOCK_NAME, hold_recorded(lock.held()))
            await record.hold(_SPAN_NAME, hold_recorded_blocking(span, party))
            try:
                yield record
            except asyncio.CancelledError:
                cancelled = True
                raise
            completed = True
    finally:
        held = record._report(completed=completed, cancelled=cancelled)
    if completed and held is not None:
        # Raised outside the handler, so the error keeps the context it was raised with.
        raise held


def _log_release_failure(name: str, error: Exception, *, completed: bool, cancelled: bool) -> None:
    """ERROR-log the failed release ``name`` of the write exclusion, with its traceback, naming what it leaves behind.

    ``completed`` is whether the write's body completed, which is its persist; a body that raised
    states only that, since its own error names what it wrote.
    """
    if not completed:
        raised = "the writer's cancellation" if cancelled else "its own error"
        outcome = f"the write raised before it completed, and {raised} is raised"
    elif cancelled:
        outcome = (
            "the write persisted and the change stands, but the writer was cancelled, so its broadcast does not run"
        )
    else:
        outcome = "the write persisted and the change stands; its broadcast still runs"
    logger.error(
        "the config write failed to release %s: %s — %s; what it held may stay held until this process exits, "
        "so a later write can block or be refused until then",
        name,
        named_error_text(error),
        outcome,
        exc_info=error,
    )
