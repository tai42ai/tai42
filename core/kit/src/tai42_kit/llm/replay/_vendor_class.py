"""Put replay hooks in front of a vendor's client class."""

from collections.abc import Hashable
from functools import cache
from typing import Any, cast

from tai42_kit.llm.replay._calls import ReplayCalls


def with_replay_hooks[T](vendor: type[T], mixin: type[Any], replay: ReplayCalls, **constants: Hashable) -> type[T]:
    """A subclass of ``vendor`` whose ``mixin`` hooks answer through ``replay``; ``constants`` are set on the mixin.

    It keeps the vendor's name, which LangChain derives the serialized id and the monitoring name from.
    """
    return cast("type[T]", _subclass(vendor, mixin, replay, **constants))


@cache
def _subclass(vendor: type[Any], mixin: type[Any], replay: ReplayCalls, **constants: Hashable) -> type[Any]:
    # Bound on the plain mixin: a pydantic vendor would take an underscore name in its own namespace
    # for a private instance attribute.
    bound = type(mixin.__name__, (mixin,), {"_replay": replay, **constants})
    namespace = {"__module__": vendor.__module__, "__qualname__": vendor.__qualname__, "__doc__": vendor.__doc__}
    return type(vendor.__name__, (bound, vendor), namespace)
