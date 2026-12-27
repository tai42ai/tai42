"""The failure of the lifecycle handlers a boot or a rebuild runs."""

from tai42_kit.db import DatabaseNotConfiguredError
from tai42_kit.settings import NotConfiguredError


class LifecycleHandlersError(RuntimeError):
    """One or more lifecycle handlers raised; ``errors`` pairs each handler's name with its error."""

    def __init__(self, errors: list[tuple[str, Exception]]) -> None:
        """Name every failed handler with its error in the message."""
        super().__init__("lifecycle handlers failed: " + ", ".join(f"{name}: {exc!r}" for name, exc in errors))
        self.errors = tuple(errors)

    def caller_text(self) -> str | None:
        """The text of every handler error written for the caller, one per line; ``None`` when there is none.

        Those are a refusal for an unset setting and a plugin that cannot be loaded; any other
        error may carry internal detail.
        """
        # Imported here: the marketplace and plugin modules stay out of the app's import chain.
        from tai42_skeleton.marketplace.compat import CorePluginBootError
        from tai42_skeleton.plugins.registry import StudioPluginError

        written_for_the_caller = (
            NotConfiguredError,
            DatabaseNotConfiguredError,
            CorePluginBootError,
            StudioPluginError,
        )
        return "\n".join(str(exc) for _, exc in self.errors if isinstance(exc, written_for_the_caller)) or None
