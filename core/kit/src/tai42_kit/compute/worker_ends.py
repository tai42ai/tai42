"""The library's process pool with each worker ended for the job it runs, and for no other.

The library ends a job that ran out of time or was cancelled by ending the worker it last knew the job on. By then the
worker may have finished that job and taken the next one, whose end nobody asked for. Here the workers' reports are
read up to date first, with no worker able to take a job meanwhile, so a job still held then is the one its worker runs.
"""

from __future__ import annotations

import threading
import traceback
from concurrent.futures import CancelledError
from typing import Any, override

from pebble import ProcessPool
from pebble.common.types import Result, ResultStatus
from pebble.pool.base_pool import Task
from pebble.pool.channel import WorkerChannel
from pebble.pool.process import PoolManager, WorkerManager


class _CutOffSendWorkerManager(WorkerManager):
    """The library's worker manager; the error of a send a closed pipe cuts off holds no view of the job's bytes."""

    @override
    def dispatch(self, task: Task) -> None:
        """Send ``task`` to the workers."""
        try:
            super().dispatch(task)
        except Exception as error:
            # The task keeps this error, and the error's traceback the task. A view of the job's bytes left in the
            # traceback's frames would stop their buffer from closing as the collector frees that ring, which the
            # interpreter reports as an ignored exception.
            traceback.clear_frames(error.__traceback__)
            if error.__cause__ is not None:
                traceback.clear_frames(error.__cause__.__traceback__)
            raise


class _JobEndingPoolManager(PoolManager):
    """The library's pool manager, whose sweep over the jobs to end asks which job a worker runs as it ends it."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.worker_manager = _CutOffSendWorkerManager(
            self.context.workers, self.context.worker_parameters, self.worker_manager.mp_context
        )
        # Held from a report's read until it is booked, so whoever holds it finds no report in between.
        self._reports = threading.Lock()

    @override
    def process_next_message(self, timeout: float) -> None:
        """Book the workers' next report, waiting for one up to ``timeout``."""
        try:
            waiting = self._pool_channel.poll(timeout)
        except OSError:
            # The library's own read raises it as the pool's failure.
            waiting = True
        if waiting:
            with self._reports:
                super().process_next_message(0)

    @override
    def update_tasks(self) -> None:
        """End each job that ran out of time or was cancelled, with the worker running it."""
        for task in self.task_manager.timeout_tasks():
            self._end(task, TimeoutError("Task timeout", task.timeout))
        for task in self.task_manager.cancelled_tasks():
            self._end(task, CancelledError())

    def _end(self, task: Task, error: BaseException) -> None:
        """End ``task`` with ``error``, unless its worker finished it; one mid-transfer is left for the next sweep."""
        # A worker takes a job, and reports it taken, under this lock.
        with self._workers_channel.lock(block=False) as locked:
            if not locked:
                return
            with self._reports:
                while self._pool_channel.poll(0):
                    super().process_next_message(0)
            if task.id in self.task_manager.tasks and self.worker_manager.maybe_stop_worker(task.worker_id):
                self.task_manager.task_done(task.id, Result(ResultStatus.FAILURE, error))

    @property
    def _pool_channel(self) -> Any:
        return self.worker_manager.pool_channel

    @property
    def _workers_channel(self) -> WorkerChannel:
        channel = self.worker_manager.workers_channel
        if channel is None:
            raise RuntimeError("the pool's workers are not started")
        return channel


class JobEndingProcessPool(ProcessPool):
    """The library's process pool; a job's end by its timeout or its cancel ends the worker running it alone."""

    def __init__(self, *, max_workers: int, initializer: Any, context: Any) -> None:
        """The library's own parameters."""
        super().__init__(max_workers=max_workers, initializer=initializer, context=context)
        self._pool_manager = _JobEndingPoolManager(self._context, context)
