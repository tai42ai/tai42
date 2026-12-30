"""The handlers of one lifecycle hook: the process's own and those its generation's manifest modules registered."""

from collections.abc import Callable, Iterator, MutableMapping


class HandlerTable(MutableMapping[str, Callable]):
    """The handlers of one hook by name, the process's own first, each group in registration order.

    ``of_generation`` answers the handlers the manifest modules of the caller's generation registered,
    ``None`` where that generation has imported none: they end with that generation, and one stands in
    for the process's own of its name.
    """

    def __init__(self, of_generation: Callable[[], dict[str, Callable] | None]) -> None:
        """Start with no handler of the process's own."""
        self._own: dict[str, Callable] = {}
        self._of_generation = of_generation

    def register_for_generation(self, name: str, handler: Callable) -> None:
        """Register ``handler`` for the caller's generation alone."""
        registered = self._of_generation()
        if registered is None:
            raise RuntimeError(f"lifecycle handler {name!r} is a generation's, and no generation is being built")
        registered[name] = handler

    def __getitem__(self, name: str) -> Callable:
        """The handler registered as ``name``."""
        return self._all()[name]

    def __setitem__(self, name: str, handler: Callable) -> None:
        """Register ``handler`` as the process's own, for every generation."""
        self._own[name] = handler

    def __delitem__(self, name: str) -> None:
        """Remove every handler registered as ``name``."""
        del self._all()[name]
        self._own.pop(name, None)
        (self._of_generation() or {}).pop(name, None)

    def __iter__(self) -> Iterator[str]:
        """The names, in the order their handlers run."""
        return iter(self._all())

    def __len__(self) -> int:
        """How many names have a handler."""
        return len(self._all())

    def _all(self) -> dict[str, Callable]:
        return {**self._own, **(self._of_generation() or {})}
