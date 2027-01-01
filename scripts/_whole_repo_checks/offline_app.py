"""Importing the shipped modules without a running app: a stand-in for it, and a new process to import them in."""

from __future__ import annotations

import importlib
import multiprocessing
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from tai42_contract.app import tai42_app

from _whole_repo_checks.shipped import ShippedPackage


class _Seam:
    """Accepts any registration: an attribute is another seam, a call a decorator or a decorator factory."""

    def __getattr__(self, name: str) -> Any:
        return _Seam()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if len(args) == 1 and not kwargs and callable(args[0]):
            return args[0]
        return _Seam()


def is_stand_in(value: Any) -> bool:
    """Whether ``value`` is what a registration through the stand-in gave back, in place of a value of the app's."""
    return isinstance(value, _Seam)


@dataclass(frozen=True)
class RecordedRoute:
    """A route a module registered as it was imported."""

    path: str
    methods: tuple[str, ...]
    handler: Callable[..., Any]


class _HttpSeam(_Seam):
    """The app's ``http`` seam, keeping each route registered through it."""

    def __init__(self) -> None:
        self.routes: list[RecordedRoute] = []

    def custom_route(self, path: str, methods: list[str], *_args: Any, **_kwargs: Any) -> Callable[..., Any]:
        def register(handler: Callable[..., Any]) -> Callable[..., Any]:
            self.routes.append(RecordedRoute(path, tuple(methods), handler))
            return handler

        return register


class OfflineApp(_Seam):
    """An app that accepts every registration and serves nothing; ``http.routes`` holds the routes it was given."""

    def __init__(self) -> None:
        self.http = _HttpSeam()


@contextmanager
def offline_app() -> Iterator[OfflineApp]:
    """Bind an :class:`OfflineApp` to ``tai42_app`` for the block.

    A module registers once, at its first import: an app sees only what the modules first imported in its block
    register.
    """
    app = OfflineApp()
    with tai42_app.bound(app):
        yield app


def import_shipped_modules(packages: Iterable[ShippedPackage]) -> None:
    """Import every module of ``packages`` but each ``__main__``, which runs a program when imported."""
    for package in packages:
        for module in package.modules:
            if module.rpartition(".")[2] != "__main__":
                importlib.import_module(module)


def in_new_process[**P, T](work: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """The result of ``work`` in a process that has imported none of the shipped modules, so each still registers."""
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        return pool.submit(work, *args, **kwargs).result()
