"""The library's process pool as the kit adjusts it: a send cut off by a closed pipe."""

from __future__ import annotations

import multiprocessing
import weakref
from concurrent.futures.process import BrokenProcessPool
from multiprocessing.reduction import ForkingPickler

import pytest
from pebble import ProcessFuture
from pebble.pool.base_pool import Task, TaskPayload

from tai42_kit.compute.worker_ends import JobEndingProcessPool


@pytest.mark.parametrize(("closed_end", "error"), [("writer", TypeError), ("reader", BrokenProcessPool)])
def test_the_error_of_a_send_a_closed_pipe_cuts_off_holds_no_view_of_the_jobs_bytes(
    monkeypatch: pytest.MonkeyPatch, closed_end: str, error: type[Exception]
) -> None:
    pool = JobEndingProcessPool(
        max_workers=1, max_tasks=1, initializer=None, context=multiprocessing.get_context("spawn")
    )
    workers = pool._pool_manager.worker_manager
    workers.create_channels()
    assert workers.pool_channel is not None
    assert workers.workers_channel is not None
    end = workers.pool_channel.writer if closed_end == "writer" else workers.workers_channel.reader
    views: list[weakref.ref[memoryview]] = []
    dumps = ForkingPickler.dumps

    def closed_before_the_write(job: object) -> memoryview:
        view = dumps(job)
        views.append(weakref.ref(view))
        end.close()
        return view

    monkeypatch.setattr(ForkingPickler, "dumps", closed_before_the_write)

    with pytest.raises(error) as raised:
        workers.dispatch(Task(0, ProcessFuture(), None, TaskPayload(len, ("x",), {})))
    workers.close_channels()

    assert raised.value.__traceback__ is not None
    assert [view() for view in views] == [None]
