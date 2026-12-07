"""The failure of the lifecycle handlers a boot or a rebuild runs."""

from tai42_kit.db import DatabaseNotConfiguredError
from tai42_kit.settings import NotConfiguredError


class LifecycleHandlersError(RuntimeError):
    """One or more lifecycle handlers raised; ``errors`` pairs each handler's name with its error."""

    def __init__(self, errors: list[tuple[str, Exception]]) -> None:
        """Name every failed handler with its error in the message."""
        super().__init__("lifecycle handlers failed: " + ", ".join(f"{name}: {exc!r}" for name, exc in errors))
        self.errors = tuple(errors)

    def not_configured(self) -> str | None:
        """The text of every handler that refused for an unset setting, one per line; ``None`` when none did."""
        refusals = [
            str(exc) for _, exc in self.errors if isinstance(exc, (NotConfiguredError, DatabaseNotConfiguredError))
        ]
        return "\n".join(refusals) or None
