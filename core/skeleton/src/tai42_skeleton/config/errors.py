"""The errors the config pipeline raises that its callers outside the pipeline catch by type."""

from __future__ import annotations

from collections.abc import Sequence


class OrphanEnvWriteError(RuntimeError):
    """A combined env+manifest op whose manifest was not written after its settings were.

    The settings are written first and stay: taking them back could leave a marker that names one
    resolving silently to ``"N/A"``. ``reason`` says why the manifest was not written, ``settings``
    names the ones written; the message says both, and with ``rerun`` that the same change may be run
    again. A ``RuntimeError``, not a ``ValueError``, so no operation answers a partial failure as a 400.
    """

    def __init__(self, reason: str, *, settings: Sequence[str], rerun: bool) -> None:
        """Refuse for ``reason``, the ``settings`` standing; ``rerun`` where the same change is not refused itself."""
        lines = [reason]
        if settings:
            lines.append(f"The settings written before it stay as written: {', '.join(settings)}.")
        if rerun:
            lines.append("Run the same change again to write the manifest.")
        super().__init__("\n".join(lines))
        self.reason = reason
        self.settings = tuple(settings)


class ManifestSchemaError(ValueError):
    """The resolved manifest projection breaks the ``Manifest`` schema.

    The message names each declared field path beside its rule and never a resolved value. A
    ``ValueError`` so an operation's ``except ValueError`` answers it as a 400; typed so a writer that
    composed the document itself can tell a schema break from a refusal of the caller's input.
    """


class UnstartableConfigError(ValueError):
    """A config the server cannot start with, refused before anything is written.

    ``cause`` is what the build under that config raised, in words written for the caller. A ``ValueError`` so an
    operation's ``except ValueError`` answers it as a 400.
    """

    def __init__(self, cause: str) -> None:
        """Refuse with the words of ``cause``."""
        super().__init__(f"the server cannot start with this config: {cause}")
