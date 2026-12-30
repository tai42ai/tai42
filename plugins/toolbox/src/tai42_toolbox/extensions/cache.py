"""The ``cache`` tool extension (WRAPPER kind).

Branches a tool into a ``<tool>_cache`` variant that memoizes a result for the call's arguments, the
person it acts for, its session and its connection, adding one reserved control kwarg ``exp``
(seconds-to-live) so the branch stays schema-preserving.
Concurrent identical calls single-flight on a per-key lock. The store is process-local and the
extension does NOT set ``requires_body_locality``: under an execution-relocating extension each
worker holds its own store, so a cross-worker call is a miss — a hit-rate cost, never a wrong result.
A tool whose result holds an iterator inside another value must make it a list first: a cached copy
of it is empty.
"""

import inspect

from makefun import create_function
from tai42_contract.app import tai42_app
from tai42_contract.connectors.call import NoCallConnectionError, call_connection
from tai42_contract.extensions import ExtensionKind
from tai42_contract.interactions import ParkSignal
from tai42_contract.states.context import current_state_context
from tai42_kit.utils.data import makefun_func_name, tool_has_error
from tai42_kit.utils.off_loop_call import call_off_loop

from tai42_toolbox._internal.extensions.cache_store import MISS, CacheStore, Caller, call_key
from tai42_toolbox._internal.extensions.signature import with_added_params


def _current_caller() -> Caller:
    """Whom the running call acts for, each part ``None`` where the call has none."""
    identity = tai42_app.interactions.current_fire_identity()
    context = current_state_context()
    try:
        connection_id = call_connection().id
    except NoCallConnectionError:
        # The tool declares no connector: no connection is part of what its result depends on.
        connection_id = None
    return Caller(
        user_id=None if identity is None else identity[0],
        thread=None if context is None else context.thread,
        connection_id=connection_id,
    )


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="cache")
def cache(func, name, description):
    """Branch ``func`` into a memoizing variant."""
    store = CacheStore()

    async def wrapper(*args, **kwargs):
        exp = kwargs.pop("exp", None)
        key = call_key(_current_caller(), args, kwargs)

        # 1. Fast-path read (no lock).
        value = store.read(key)
        if value is not MISS:
            return value

        # 2. Single-flight: the first caller computes and writes; concurrent callers for the
        # same key wait on the lock, then read the written value instead of re-executing.
        async with store.key_lock(key):
            value = store.read(key)
            if value is not MISS:
                return value

            result = await call_off_loop(func, *args, **kwargs)

            # Only an answer is memoized. A failed tool is handed back as an MCP ``isError`` result
            # (the platform returns it, it does not raise) and a paused one as its park signal; either,
            # once stored, would be re-served for the key's lifetime, so it is returned to the caller
            # and the next identical call re-executes.
            if not (tool_has_error(result) or isinstance(result, ParkSignal)):
                store.write(key, result, exp)
            return result

    # Present the wrapped tool's signature plus the reserved ``exp`` control kwarg.
    sig = inspect.signature(func)
    exp_param = inspect.Parameter("exp", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=float | None)
    new_sig = with_added_params(sig, exp_param)

    return create_function(
        func_signature=new_sig,
        func_impl=wrapper,
        # A refused argument is told under this name.
        func_name=makefun_func_name(name),
        module_name=func.__module__,
        doc=description,
    )


# The apply site subtracts these reserved kwargs from the branch's input schema before checking
# a WRAPPER preserves the wrapped tool's schema. The attribute rides on the factory.
cache.reserved_params = frozenset({"exp"})
