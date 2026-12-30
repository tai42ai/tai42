"""The failure of a run as Celery stores it with its task, read back whole wherever the result is read.

Celery stores of an exception its class and its ``args``, and raises the class anew from them.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.interactions import RunTerminalFailed
from tai42_kit.backend.job_end import revived_failure


class StoredRunFailure(RunTerminalFailed):
    """A run's failure whose ``args`` are its whole failed end, as JSON data, and its text.

    The text alone is shown, as the failure it stands for shows it: Celery logs an exception and puts it on its events.
    """

    def __init__(self, end: dict[str, Any], text: str) -> None:
        """Carry the failed end that :func:`~tai42_kit.backend.job_end.stored_failure` gave as ``end``."""
        failure = revived_failure(end)
        super().__init__(failure.outcome, reply=failure.reply, run_delivery_id=failure.run_delivery_id)
        self.args = (end, text)

    def __str__(self) -> str:
        """The failure's text."""
        return self.args[1]

    def __repr__(self) -> str:
        """The failure's class and text."""
        return f"{RunTerminalFailed.__name__}({str(self)!r})"
