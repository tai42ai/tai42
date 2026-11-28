"""An act under a key's hold: its work runs while its take is renewed, then its release or its abort.

A take has two exits, both run by the claim's frame (:func:`~tai42_kit.sandbox.claims.run_held`).
The release writes the key's new state fenced by the take's token; the abort, on a work that
raised (a refusal of a verb the provider lacks among the errors), hands the key back as the take
found it and re-raises the work's error, and nothing else of the act runs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tai42_kit.sandbox.claims import run_held, timeout_ms
from tai42_kit.sandbox.ledger import ReleaseMode, SessionLedger, TakeResult


async def act_under_take[T](
    ledger: SessionLedger,
    workspace_key: str,
    taken: TakeResult,
    work: Callable[[], Awaitable[T]],
    *,
    timeout_seconds: float,
    what: str,
    row_id: str,
    mode: ReleaseMode,
    fields: Callable[[T], dict[str, object]] | None = None,
    abort_row_id: str = "",
    abort_mode: ReleaseMode = "keep",
    abort_fields: dict[str, object] | None = None,
) -> T:
    """Run ``work`` under ``taken``, renewed every third of ``timeout_seconds``, then release or abort the take.

    The release is ``mode`` on row ``row_id``, writing ``fields`` of the work's result; one that
    changed nothing is a :class:`~tai42_kit.sandbox.claims.ClaimLostError`.
    The abort is ``abort_mode`` on row ``abort_row_id`` with ``abort_fields``.
    """

    async def _renew() -> bool:
        return await ledger.renew(workspace_key, taken.hold, timeout_ms=timeout_ms(timeout_seconds)) == "held"

    return await run_held(
        work,
        renew=_renew,
        release=lambda result: ledger.release(
            workspace_key, taken.hold, row_id=row_id, mode=mode, fields=None if fields is None else fields(result)
        ),
        abort=lambda: ledger.abort(workspace_key, taken, row_id=abort_row_id, mode=abort_mode, fields=abort_fields),
        timeout_seconds=timeout_seconds,
        what=what,
    )
