"""Import every ``tai42_skeleton`` module as the first skeleton import of its own process.

Run as ``python -I isolated_import_driver.py [--package NAME] [--path DIR]
[--import-timeout SECONDS] [--bind-timeout SECONDS]`` (default package
``tai42_skeleton``; ``--path`` puts ``DIR`` first on ``sys.path``); prints one JSON object whose ``failures`` maps each
module that failed to import on its own to its error, ``{}`` when every module
imports.

Each module's import is bounded by ``--import-timeout`` (default
:data:`DEFAULT_IMPORT_TIMEOUT_SECONDS`), counted from the moment its child reports
that its own start is done; that start (binding the stand-in app) has its own
bound, ``--bind-timeout`` (default :data:`DEFAULT_BIND_TIMEOUT_SECONDS`), and a
child that outlives it fails naming the stand-in binding. A child still
importing when its bound runs out is killed from outside (SIGKILL, which no code in the import can catch)
and its module fails, named, with the bound in the error. A module whose own
import does not finish, inside the package or outside it, is named once: every
module that imports it is refused that import in its child and fails as
importing it, even when it catches the refusal, without waiting a bound of its
own. So each distinct hanging module costs two bounds however many modules
import it: one in the hang probe below, and one in its own child, where it
is judged alone (those children run in parallel, one per CPU).

Each module is imported in a child forked from a process that has imported
nothing but the driver's own standard-library modules, so the module under test
starts every import it reaches, inside the package or outside it, and its own
import order and its dependencies' state are the ones exercised. The modules
that hang are found first, in a throw-away hang probe child that binds the
stand-in app and imports every module of the package; an error there is not
judged, because every module is then imported and judged on its own. The probe child
announces each module body as it starts and ends, whatever package the module
belongs to, and the parent kills the probe when no body finishes or starts
within the bound; the innermost module still running is the one that hung, and
the probe is started again with that module refused, so the probe costs at most
one bound per distinct module that hangs, on top of its ordinary import time.

A module that registers on the app at import (a router, a builtin tool) refuses
loudly through the unbound ``tai42_app`` handle in a process that bound no app.
Such a module is imported again in a fresh child with a stand-in app bound, and
that import must complete, so an import cycle behind the registration still
fails here.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import selectors
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Sequence
from importlib.machinery import ModuleSpec
from pathlib import Path
from typing import Any

DEFAULT_PACKAGE = "tai42_skeleton"
UNBOUND_HANDLE_MODULE = "tai42_contract/app/handle.py"

# The per-module import bound. The slowest skeleton module, imported first in its own child
# with every sibling child running, took 47.0 s with twenty children sharing four cores of a
# 20-core host; the bound is ten times that, rounded up to whole minutes, so only an import
# that never finishes reaches it.
DEFAULT_IMPORT_TIMEOUT_SECONDS = 480.0

# The stand-in app binding's bound, separate from the per-module bound: a child that binds the
# stand-in app first loads its whole closure (about 400 modules) before it imports the module
# under test, so that start is not any one module's import. It took 14.5 s at most on a 20-core
# host at load average 298; the bound is ten times that, rounded up to whole minutes.
DEFAULT_BIND_TIMEOUT_SECONDS = 180.0

# The line a child writes once its own start (the stand-in binding, the refusals) is done.
_READY = b"R\n"


class _RefusedModuleError(Exception):
    """Raised in a child for an import of a module whose own import did not finish within the bound.

    Not an ``ImportError``, so an optional-import fallback does not take it for a missing module;
    the child's verdict reads :attr:`_RefuseModules.refusals`, so it holds even when the
    importer catches this error.
    """

    def __init__(self, refused: str) -> None:
        super().__init__(f"{refused} is refused here: its own import did not finish within the bound")
        self.refused = refused


class _RefuseModules:
    """A ``sys.meta_path`` finder that refuses the named modules and records every refusal it makes."""

    def __init__(self, refused: Iterable[str]) -> None:
        self._refused = frozenset(refused)
        self.refusals: list[str] = []

    def find_spec(self, fullname: str, path: Sequence[str] | None = None, target: object = None) -> ModuleSpec | None:
        if fullname in self._refused:
            self.refusals.append(fullname)
            raise _RefusedModuleError(fullname)
        return None


def _refuse(refused: Iterable[str]) -> _RefuseModules:
    """Install a :class:`_RefuseModules` for ``refused`` first on ``sys.meta_path`` and return it."""
    finder = _RefuseModules(refused)
    sys.meta_path.insert(0, finder)
    return finder


def module_names(src: Path, package: str) -> list[str]:
    """Every importable module under ``package`` (found in ``src``), packages included."""
    names = []
    for path in sorted((src / package).rglob("*.py")):
        parts = list(path.relative_to(src).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        names.append(".".join(parts))
    return names


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]
    os.close(fd)


def _bind_stand_in_app() -> None:
    from unittest.mock import MagicMock

    from tai42_contract.app import tai42_app

    tai42_app.bind(MagicMock())


class _AnnouncingLoader:
    """Wraps a loader so ``boundary("S", module)`` runs before the module's body and ``boundary("E", module)`` after."""

    def __init__(self, loader: Any, name: str, boundary: Callable[[str, str], None]) -> None:
        self._wrapped = loader
        self._name = name
        self._boundary = boundary

    def create_module(self, spec: ModuleSpec) -> Any:
        return self._wrapped.create_module(spec)

    def exec_module(self, module: Any) -> None:
        self._boundary("S", self._name)
        try:
            self._wrapped.exec_module(module)
        finally:
            self._boundary("E", self._name)

    def __getattr__(self, attribute: str) -> Any:
        return getattr(self._wrapped, attribute)


class _AnnounceImports:
    """A ``sys.meta_path`` finder that wraps every newly imported module's loader in an :class:`_AnnouncingLoader`.

    Every module is announced, inside the package or outside it, so the innermost module still
    running when an import stalls is the one whose body stalled. A loader without ``exec_module``
    is left unwrapped: the import system loads it through its own path.
    """

    def __init__(self, boundary: Callable[[str, str], None]) -> None:
        self._boundary = boundary

    def find_spec(self, fullname: str, path: Sequence[str] | None = None, target: Any = None) -> ModuleSpec | None:
        later = sys.meta_path[sys.meta_path.index(self) + 1 :]
        for finder in later:
            find_spec = getattr(finder, "find_spec", None)
            spec = find_spec(fullname, path, target) if find_spec is not None else None
            if spec is not None:
                if spec.loader is not None and hasattr(spec.loader, "exec_module"):
                    spec.loader = _AnnouncingLoader(spec.loader, fullname, self._boundary)
                return spec
        return None


def _probe_once(names: list[str], refused: frozenset[str], import_timeout: float, bind_timeout: float) -> str | None:
    """Run one hang probe child; return the module whose import outlived the bound, or ``None`` when none did.

    The child writes ``S <thread> <module>`` when a module's body starts running and
    ``E <thread> <module>`` when it ends (nested imports included, every thread and every package,
    the stand-in binding's among them), ``R`` once it has bound the stand-in app, and ``D`` once
    every module's import has returned. The parent allows
    ``bind_timeout`` seconds for the binding, then ``import_timeout`` seconds after ``R`` and after
    every later line; when that runs out it kills the child from outside and returns
    the module started last of those still running, the innermost one, whose own body did not finish.
    """
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)

        def announce(kind: str, module: str) -> None:
            os.write(write_fd, f"{kind} {threading.get_ident()} {module}\n".encode())

        sys.meta_path.insert(0, _AnnounceImports(announce))
        _bind_stand_in_app()
        os.write(write_fd, _READY)
        _refuse(refused)
        for name in names:
            try:
                importlib.import_module(name)
            except Exception:  # judged per module by the forked children, never here
                continue
        _write_all(write_fd, b"D\n")
        os._exit(0)
    os.close(write_fd)
    running: list[tuple[str, str]] = []
    ready = False
    deadline = time.monotonic() + bind_timeout
    received = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(read_fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                os.close(read_fd)
                if not ready:
                    raise RuntimeError(
                        f"the stand-in binding in the hang probe did not finish within {bind_timeout:.0f} s"
                    )
                if not running:
                    raise RuntimeError(
                        f"the hang probe went {import_timeout:.0f} s with no module running (between imports)"
                    )
                return running[-1][1]
            chunk = os.read(read_fd, 1 << 16)
            if not chunk:
                break
            received += chunk
            while b"\n" in received:
                line, _, rest = bytes(received).partition(b"\n")
                received = bytearray(rest)
                kind, _, value = line.decode().partition(" ")
                if kind == "R":
                    ready = True
                elif kind in ("S", "E"):
                    thread, _, module = value.partition(" ")
                    entry = (thread, module)
                    if kind == "S":
                        running.append(entry)
                    else:
                        started = [index for index, item in enumerate(running) if item[0] == thread]
                        if not started or running[started[-1]] != entry:
                            raise RuntimeError(f"the hang probe reported the end of {module} out of order")
                        del running[started[-1]]
                elif kind == "D":
                    os.close(read_fd)
                    _, status = os.waitpid(pid, 0)
                    if status != 0:
                        raise RuntimeError(f"the hang probe child exited with status {status}")
                    return None
                if ready:
                    deadline = time.monotonic() + import_timeout
    os.close(read_fd)
    _, status = os.waitpid(pid, 0)
    raise RuntimeError(
        f"the hang probe child ended without its result (status {status}) while running "
        f"{[module for _thread, module in running] or 'nothing'}"
    )


def _modules_that_hang(names: list[str], import_timeout: float, bind_timeout: float) -> set[str]:
    """The modules whose own import outlived the bound in a hang probe child importing every one of ``names``.

    Read in throw-away probe children. A module whose import outlives the bound is remembered and
    refused in every later probe child, so neither it nor any module importing it costs the probe
    another bound; the probe runs at most once more than the number of distinct modules that hang.
    """
    hung: set[str] = set()
    while True:
        outcome = _probe_once(names, frozenset(hung), import_timeout, bind_timeout)
        if outcome is None:
            return hung
        hung.add(outcome)


def _refused_by_unbound_handle(exc: BaseException) -> bool:
    """Whether ``exc`` is the unbound ``tai42_app`` handle's own refusal."""
    if not isinstance(exc, AttributeError) or "accessed before bind()" not in str(exc):
        return False
    frames = traceback.extract_tb(exc.__traceback__)
    return bool(frames) and frames[-1].filename.replace(os.sep, "/").endswith(UNBOUND_HANDLE_MODULE)


def _spawn(name: str, *, bind: bool, refused: frozenset[str], import_timeout: float) -> tuple[int, int]:
    """Fork a child that imports ``name`` first and writes its verdict; return ``(pid, read_fd)``.

    The modules in ``refused`` did not finish their own import within the bound; an import of
    one of them in this child is refused, and ``name`` fails as importing it whether or not
    its import catches the refusal. The child writes ``R`` once its own start (the stand-in
    binding when ``bind``) is done, then its verdict.
    """
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        verdict: dict[str, str] = {"status": "ok"}
        refuser = _refuse(refused)
        try:
            if bind:
                _bind_stand_in_app()
            os.write(write_fd, _READY)
            importlib.import_module(name)
        except BaseException as exc:  # the verdict carries every failure to the parent
            if not refuser.refusals and not bind and _refused_by_unbound_handle(exc):
                verdict = {"status": "registers"}
            else:
                verdict = {"status": "error", "error": "".join(traceback.format_exception(exc))}
        if refuser.refusals:
            verdict = {
                "status": "error",
                "error": (
                    f"{name} imports {refuser.refusals[0]}, whose import did not finish within {import_timeout:.0f} s"
                ),
            }
        _write_all(write_fd, json.dumps(verdict).encode())
        os._exit(0)
    os.close(write_fd)
    return pid, read_fd


def _import_each(
    names: list[str],
    *,
    bind: bool,
    import_timeout: float,
    bind_timeout: float,
    refused: frozenset[str] = frozenset(),
) -> dict[str, dict[str, str]]:
    """Import each module first in its own forked child, at most one child per CPU at a time.

    Every running child's pipe is drained as its bytes arrive and the child is reaped only
    after its pipe reaches end-of-file, so a verdict larger than the pipe buffer never
    leaves a child blocked in its write while the parent waits for it. A child gets
    ``bind_timeout`` seconds for its own start and, once it writes ``R``, ``import_timeout``
    seconds for its import; a child past either is killed, and its module fails with an
    error naming the stand-in binding or the import, and the bound.
    """
    limit = os.cpu_count() or 2
    pending = iter(names)
    selector = selectors.DefaultSelector()
    received: dict[int, bytearray] = {}
    deadlines: dict[int, float] = {}
    started: set[int] = set()
    timed_out: set[int] = set()
    verdicts: dict[str, dict[str, str]] = {}

    def start_next() -> bool:
        name = next(pending, None)
        if name is None:
            return False
        pid, read_fd = _spawn(name, bind=bind, refused=refused, import_timeout=import_timeout)
        received[read_fd] = bytearray()
        deadlines[read_fd] = time.monotonic() + bind_timeout
        selector.register(read_fd, selectors.EVENT_READ, (name, pid))
        return True

    def kill_overdue() -> None:
        now = time.monotonic()
        for read_fd, deadline in deadlines.items():
            if read_fd not in timed_out and deadline <= now:
                _name, pid = selector.get_key(read_fd).data
                os.kill(pid, signal.SIGKILL)
                timed_out.add(read_fd)

    while len(received) < limit and start_next():
        pass
    while received:
        waiting = [deadline for read_fd, deadline in deadlines.items() if read_fd not in timed_out]
        timeout = max(0.0, min(waiting) - time.monotonic()) if waiting else None
        for key, _events in selector.select(timeout):
            read_fd = key.fd
            chunk = os.read(read_fd, 1 << 16)
            if chunk:
                received[read_fd] += chunk
                if read_fd not in started and received[read_fd].startswith(_READY):
                    started.add(read_fd)
                    del received[read_fd][: len(_READY)]
                    deadlines[read_fd] = time.monotonic() + import_timeout
                continue
            name, pid = key.data
            selector.unregister(read_fd)
            os.close(read_fd)
            data = bytes(received.pop(read_fd))
            del deadlines[read_fd]
            was_started = read_fd in started
            started.discard(read_fd)
            _, status = os.waitpid(pid, 0)
            if read_fd in timed_out:
                timed_out.discard(read_fd)
                verdicts[name] = {
                    "status": "error",
                    "error": (
                        f"the import of {name} did not finish within {import_timeout:.0f} s"
                        if was_started
                        else f"the stand-in binding for {name} did not finish within {bind_timeout:.0f} s"
                    ),
                }
            elif status != 0 or not data:
                verdicts[name] = {"status": "error", "error": f"the import child exited with status {status}"}
            else:
                verdicts[name] = json.loads(data)
            start_next()
        kill_overdue()
    selector.close()
    return verdicts


def main() -> None:
    """Print the modules that do not import on their own, with their errors, as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", default=DEFAULT_PACKAGE)
    parser.add_argument("--path", type=Path, default=None)
    parser.add_argument("--import-timeout", type=float, default=DEFAULT_IMPORT_TIMEOUT_SECONDS)
    parser.add_argument("--bind-timeout", type=float, default=DEFAULT_BIND_TIMEOUT_SECONDS)
    args = parser.parse_args()
    package: str = args.package
    import_timeout: float = args.import_timeout
    bind_timeout: float = args.bind_timeout
    if args.path is not None:
        sys.path.insert(0, str(args.path))
    spec = importlib.util.find_spec(package)
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError(f"{package} is not importable in this interpreter")
    src = Path(next(iter(spec.submodule_search_locations))).parent
    names = module_names(src, package)
    hung_in_probe = _modules_that_hang(names, import_timeout, bind_timeout)

    timed_out_message = "the import of {name} did not finish within " + f"{import_timeout:.0f} s"
    failures: dict[str, str] = {}
    registering: list[str] = []

    def judge(batch: list[str], refused: frozenset[str]) -> None:
        first = _import_each(
            batch, bind=False, import_timeout=import_timeout, bind_timeout=bind_timeout, refused=refused
        )
        batch_registering = [name for name, verdict in first.items() if verdict["status"] == "registers"]
        registering.extend(batch_registering)
        failures.update({name: v["error"] for name, v in first.items() if v["status"] == "error"})
        second = _import_each(
            batch_registering, bind=True, import_timeout=import_timeout, bind_timeout=bind_timeout, refused=refused
        )
        failures.update({name: v["error"] for name, v in second.items() if v["status"] != "ok"})

    # The modules that hung in the probe, inside the package or outside it, are judged first, each
    # in its own child; the ones whose own import does not finish there are refused to every other
    # module's child.
    suspects = [name for name in names if name in hung_in_probe] + sorted(hung_in_probe.difference(names))
    judge(suspects, frozenset())
    hanging = frozenset(name for name in suspects if failures.get(name) == timed_out_message.format(name=name))
    judge([name for name in names if name not in hung_in_probe], hanging)
    print(json.dumps({"checked": len(names), "registering": len(registering), "failures": failures}))


if __name__ == "__main__":
    main()
