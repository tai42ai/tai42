"""Put the kit's hooks in front of a vendor's client class."""

from collections.abc import Hashable
from functools import cache
from typing import Any, cast


def with_hooks[T](vendor: type[T], mixin: type[Any], **constants: Hashable) -> type[T]:
    """A subclass of ``vendor`` whose ``mixin`` hooks run before its own; ``constants`` are set on the mixin.

    It keeps the vendor's name, which LangChain derives the serialized id and the monitoring name from.
    """
    return cast("type[T]", _subclass(vendor, mixin, **constants))


@cache
def _subclass(vendor: type[Any], mixin: type[Any], **constants: Hashable) -> type[Any]:
    # Bound on the plain mixin: a pydantic vendor would take an underscore name in its own namespace
    # for a private instance attribute.
    bound = type(mixin.__name__, (mixin,), dict(constants))
    namespace = {"__module__": vendor.__module__, "__qualname__": vendor.__qualname__, "__doc__": vendor.__doc__}
    return type(vendor.__name__, (bound, vendor), namespace)
