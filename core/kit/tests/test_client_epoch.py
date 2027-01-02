"""The client epoch: a hold keeps it still while another thread advances it and is let go whatever is raised as it is
taken or ended, and every watcher is told of an advance."""

import sys
import threading
from types import FrameType

from tai42_kit import client_epoch
from tai42_kit.client_epoch import (
    advance_client_epoch,
    client_epoch_in_hold,
    current_client_epoch,
    held_client_epoch,
    watch_client_epoch,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking


class _LockSeenWaitedFor:
    """A plain lock that tells when a second thread comes to take it while it is held."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.waited_for = threading.Event()

    def __enter__(self) -> None:
        if not self._lock.acquire(blocking=False):
            self.waited_for.set()
            self._lock.acquire()

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


def test_an_advance_waits_until_the_held_epoch_is_let_go(monkeypatch):
    lock = _LockSeenWaitedFor()
    monkeypatch.setattr(client_epoch, "_epoch_lock", lock)
    retired: list[int] = []
    advance = threading.Thread(target=lambda: retired.append(advance_client_epoch()), daemon=True)

    with held_client_epoch():
        held = client_epoch_in_hold()
        advance.start()
        assert lock.waited_for.wait(WAIT_TIMEOUT_S)
        assert retired == []
        assert client_epoch_in_hold() == held
    poll_until_blocking(lambda: not advance.is_alive())

    assert retired == [held]
    assert current_client_epoch() == held + 1


class _LimitError(Exception):
    pass


def _hold_cut_at(step: int) -> _LimitError | None:
    """Hold the epoch once, with a limit raised at the ``step``-th step of the Python code the hold runs through.

    Returns the limit, its traceback alive, or ``None`` where the hold has fewer steps.
    """
    steps = 0

    def raise_at_the_step(_frame: FrameType, _event: str, _arg: object):
        nonlocal steps
        steps += 1
        if steps == step:
            raise _LimitError
        return raise_at_the_step

    tracer = sys.gettrace()
    sys.settrace(raise_at_the_step)
    try:
        with held_client_epoch():
            client_epoch_in_hold()
    except _LimitError as limit:
        return limit
    finally:
        sys.settrace(tracer)
    return None


def test_a_hold_cut_at_any_step_by_an_exception_lets_the_epoch_go(monkeypatch):
    lock = threading.Lock()
    monkeypatch.setattr(client_epoch, "_epoch_lock", lock)

    step = 1
    while (limit := _hold_cut_at(step)) is not None:
        assert not lock.locked(), f"{limit!r} at step {step} left the epoch held"
        step += 1

    assert step > 1
    assert not lock.locked()


class _Watcher:
    """Records the epoch it finds current each time it is told; fails after when ``fails``."""

    def __init__(self, *, fails: bool = False) -> None:
        self.found: list[int] = []
        self._fails = fails

    def epoch_retired(self) -> None:
        self.found.append(current_client_epoch())
        if self._fails:
            raise RuntimeError("watcher boom")


def test_every_watcher_is_told_once_the_epoch_has_advanced_whatever_another_raises(caplog):
    watchers = [_Watcher(fails=True), _Watcher(), _Watcher(fails=True)]
    for watcher in watchers:
        watch_client_epoch(watcher)

    retired = advance_client_epoch()

    assert [watcher.found for watcher in watchers] == [[retired + 1]] * 3
    assert [record.exc_info[1].args for record in caplog.records if record.exc_info] == [("watcher boom",)] * 2
