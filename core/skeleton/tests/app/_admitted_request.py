"""A request served on a generation through the real admission wrapper, with no server."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Awaitable, Callable

from tai42_skeleton.app.admission import EpochAdmissionApp
from tai42_skeleton.app.epoch import Epoch

from ._asgi_ends import unread, unsent


def served_request(
    epoch: Epoch,
    body: Callable[[], Awaitable[None]],
    *,
    context: contextvars.Context | None = None,
    surface: object | None = None,
) -> asyncio.Task[None]:
    """Serve ``body`` as one HTTP request admitted on ``epoch`` by the real admission wrapper.

    ``surface`` is the serving surface the request's scope points at (``scope["app"]``).
    """

    async def _app(scope, receive, send) -> None:
        await body()

    scope = {"type": "http"} if surface is None else {"type": "http", "app": surface}
    served = EpochAdmissionApp(_app, epoch)(scope, unread, unsent)
    return asyncio.get_running_loop().create_task(served, context=context)
