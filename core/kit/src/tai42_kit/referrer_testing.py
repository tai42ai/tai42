"""What keeps an object alive, named for a failure message.

A chain runs from the object through what refers to it, up to a root: a task, a timer or other loop
callback, an event loop, a frame, a module attribute, or an object no other object refers to, which a running
function or native code holds. Objects are named by type, function and line; no value is shown.
"""

from __future__ import annotations

import asyncio
import functools
import gc
import types
from collections.abc import Callable

from tai42_kit.settings.cache_registry import describe_referrer

__all__ = ["referrer_chains"]

# How far a chain is followed, and how many chains are named: the shortest come first.
_MAX_LINKS = 30
_MAX_CHAINS = 6


def _is_loop_callback(obj: object) -> bool:
    # asyncio's handles and uvloop's share no base class, only their names.
    return any(base.__name__ in ("Handle", "TimerHandle") for base in type(obj).__mro__)


def _describe(obj: object) -> str:
    if isinstance(obj, asyncio.Task):
        return f"task {obj.get_name()} of {describe_referrer(obj.get_coro())}"
    if _is_loop_callback(obj):
        # uvloop shows a handle's callback to the collector alone. A cancelled handle has none.
        callbacks = [ref for ref in gc.get_referents(obj) if callable(ref) and not isinstance(ref, type)]
        return " ".join(
            [describe_referrer(obj), *(f"calling {_describe_callback(callback)}" for callback in callbacks)]
        )
    return describe_referrer(obj)


def _describe_callback(callback: object) -> str:
    while isinstance(callback, functools.partial):
        callback = callback.func
    return getattr(callback, "__qualname__", describe_referrer(callback))


def _module_attribute(module: types.ModuleType, value: object) -> str:
    names = [name for name, held in vars(module).items() if held is value]
    return f"module {module.__name__} attribute {', '.join(names)}"


def _is_root(obj: object) -> bool:
    return isinstance(obj, (types.FrameType, asyncio.Task, asyncio.AbstractEventLoop)) or _is_loop_callback(obj)


def _nothing_excused(_referrer: object) -> bool:
    return False


def _chain(reached: list[object], refers_to: list[int], position: int, root: str) -> str:
    links = [root]
    while position:
        links.append(_describe(reached[position]))
        position = refers_to[position]
    links.append(_describe(reached[0]))
    return " <- ".join(reversed(links))


def referrer_chains(target: object, *, is_excused: Callable[[object], bool] = _nothing_excused) -> list[str]:
    """The shortest referrer chains from ``target`` up to a root, at most six.

    A chain that reaches a referrer ``is_excused`` accepts is left out, so it never hides another. A coroutine
    or a generator that holds ``target`` in a local is itself a referrer: one that asks what else holds the
    target calls a plain function that reads it.
    """
    # Every object reached, each with the position of the object it refers to.
    reached: list[object] = [target]
    refers_to = [0]
    seen = {id(target)}
    chains: list[str] = []
    start = 0
    for _ in range(_MAX_LINKS):
        # A tuple, since the call below passes it on as it is: a list would be copied into a tuple no name excludes.
        level = tuple(reached[start:])
        if not level or len(chains) >= _MAX_CHAINS:
            break
        positions = {id(obj): start + offset for offset, obj in enumerate(level)}
        start = len(reached)
        # The collector scans the whole heap for each call, so a level is asked for at once.
        referrers = [ref for ref in gc.get_referrers(*level) if ref is not level and ref is not reached]
        unheld = dict(positions)
        # A module's namespace is where its chain ends: every function of the module refers to it too.
        for module in referrers:
            if isinstance(module, types.ModuleType) and (position := positions.pop(id(vars(module)), None)) is not None:
                del unheld[id(vars(module))]
                value = refers_to[position]
                chains.append(_chain(reached, refers_to, value, _module_attribute(module, reached[value])))
        for referrer in referrers:
            held = [key for ref in gc.get_referents(referrer) if (key := id(ref)) in positions]
            for key in held:
                unheld.pop(key, None)
            if not held or id(referrer) in seen:
                continue
            seen.add(id(referrer))
            if is_excused(referrer):
                continue
            if _is_root(referrer):
                chains.append(_chain(reached, refers_to, positions[held[0]], _describe(referrer)))
            else:
                reached.append(referrer)
                refers_to.append(positions[held[0]])
        # The next scan is not to find this one's own lists.
        del level, referrers
        chains.extend(
            _chain(reached, refers_to, position, "no object: a running function or native code")
            for position in unheld.values()
        )
    return chains[:_MAX_CHAINS]
