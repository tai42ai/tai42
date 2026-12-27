"""The ``reconcile_stripe_payments`` tool: the recovery layer that re-answers lost payments.

Re-derives the truth from Stripe's own Checkout Session list -- the system of record for whether
money moved -- and re-answers any paid session whose webhook never arrived, or whose hook run is
held as failed, for as long as the ask is alive. The Stripe list call, the livemode assert, the
callback pin, the answer builder and the bounded retry live in
:mod:`tai42_tools_stripe._internal.tools.stripe_client`.

This is NOT a user or agent tool: it holds the bridge secret and answers payment asks. Its callers
are the scheduler and an authed operator.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.connectors import ResolvedConnection, call_connection

from tai42_tools_stripe._internal.tools.stripe_client import (
    CallbackDoorError,
    _assert_livemode,
    build_answer_payload,
    list_checkout_sessions,
    post_answer,
    stripe_settings,
)

# Indirection point so tests can observe the inter-answer pacing without waiting; nothing else
# reads it. The pace VALUE is the settings field, never a module constant.
_sleep = asyncio.sleep


def _selected_callback_url(session: dict[str, Any]) -> str | None:
    """The session's ``tai_callback_url`` when it is a paid session carrying one, else ``None``.

    Unpaid sessions and paid sessions with no callback url are skipped, not counted.
    """
    if session.get("payment_status") != "paid":
        return None
    metadata = session.get("metadata") or {}
    return metadata.get("tai_callback_url") or None


async def _answer_session(
    connection: ResolvedConnection, session: dict[str, Any], callback_url: str
) -> tuple[str, dict[str, Any] | None]:
    """Attempt to answer one paid session.

    Returns an outcome key (``answered``/``already_answered``/``expired``/``rejected``/``withdrawn``/
    ``failed``) and, for ``failed`` only, the ``{session_id, error}`` record.

    A per-session verdict (door 404 → ``expired``, door 400 → ``rejected``, door 409 →
    ``withdrawn``) is counted, never raised. Deployment-wide breakage (door 403, livemode mismatch,
    callback-pin refusal, transport error, retry exhaustion, unrecognised 200 body) becomes ``failed`` for the
    caller's terminal raise, so one unanswerable session never aborts the rest.
    """
    session_id = session.get("id")
    try:
        _assert_livemode(connection, session)
        body = await post_answer(callback_url, build_answer_payload(session))
    except CallbackDoorError as exc:
        if exc.status == 404:
            return "expired", None
        if exc.status == 400:
            return "rejected", None
        if exc.status == 409:
            return "withdrawn", None
        return "failed", {"session_id": session_id, "error": str(exc)}
    except Exception as exc:
        # Batch collector: any non-CallbackDoorError (livemode mismatch, callback-pin refusal,
        # transport error, retry exhaustion) is recorded and surfaced by the caller's raise.
        return "failed", {"session_id": session_id, "error": str(exc)}

    status = (body.get("data") or {}).get("status")
    if status == "answered":
        return "answered", None
    if status == "already_answered":
        return "already_answered", None
    return "failed", {"session_id": session_id, "error": f"unrecognised door body: {body!r}"}


@tai42_app.tools.tool(tags={"stripe", "payments"})
async def reconcile_stripe_payments(lookback_hours: int = 26) -> dict[str, Any]:
    """Re-answer every paid Checkout Session in the lookback window the webhook path may have lost.

    Returns a per-outcome summary.

    ``lookback_hours`` is bounded ``1..168`` and raises outside it before touching Stripe: below 1
    is a no-op dressed as a run, above one week walks into the list ceiling. The default 26 covers
    a Checkout link's full ~24h lifetime plus slack. The recovery guarantee is the LOOKBACK, not
    the ask's lifetime -- an outage longer than the window needs a manual wide-window run.

    Sessions are answered SERIALLY and PACED by ``STRIPE_RECONCILE_ANSWER_INTERVAL_SECONDS``
    (default 1.2s), which paces its answers so a batch does not burst the callback door. A run
    therefore takes at least that interval for each paid session in the window, the answered ones
    too: about 240 sessions fit a background job's default limit of 300 seconds. With more, raise
    the backend's job limit (``ARQ_TASK_TIMEOUT``, ``CELERY_TASK_TIMEOUT`` or ``RQ_TASK_TIMEOUT``)
    above that time, or the run is cut and the sessions at the end of the list are never reached.

    Outcomes split on per-session vs deployment-wide: a door 404 is ``expired``, a door 400 is
    ``rejected`` and a door 409, a question withdrawn before its payment, is ``withdrawn`` --
    verdicts on one session that are counted, reported and never raised. A door
    403, a livemode mismatch, a callback-pin refusal (``CallbackUrlRefusedError``), a transport
    error, retry exhaustion and an unrecognised 200 body are all deployment-wide breakage arriving
    one session at a time: they land in ``failed`` and the run RAISES at the end, after every other
    session has been attempted. Skipped sessions (unpaid, or
    with no ``tai_callback_url``) are not this tool's business and are not counted.

    ``expired`` counts every paid session whose question is no longer held, those answered more
    than ``INTERACTIONS_IDLE_TTL_SECONDS`` ago (one day by default) among them; an answered one is
    ``already_answered`` only while its question is held. For ``expired`` to mean only payments
    never answered, raise that setting to at least the lookback (93600 for 26 hours).

    Args:
        lookback_hours: How far back to list sessions, in hours. Must be in ``1..168``.

    Returns:
        A summary ``{selected, answered, already_answered, expired, rejected, withdrawn, failed}``
        where ``selected == answered + already_answered + expired + rejected + withdrawn + len(failed)``.
    """
    if not 1 <= lookback_hours <= 168:
        raise ValueError(f"lookback_hours must be in 1..168; got {lookback_hours}")

    created_gte = int(time.time()) - lookback_hours * 3600
    connection = call_connection()
    sessions = await list_checkout_sessions(connection, created_gte)
    interval = stripe_settings().reconcile_answer_interval_seconds

    counts = {"answered": 0, "already_answered": 0, "expired": 0, "rejected": 0, "withdrawn": 0}
    failed: list[dict[str, Any]] = []
    selected = 0

    for session in sessions:
        callback_url = _selected_callback_url(session)
        if callback_url is None:
            continue

        if selected and interval > 0:
            await _sleep(interval)
        selected += 1

        outcome, error = await _answer_session(connection, session, callback_url)
        if error is not None:
            failed.append(error)
        else:
            counts[outcome] += 1

    summary = {"selected": selected, **counts, "failed": failed}
    if failed:
        raise ValueError(f"reconciliation left {len(failed)} session(s) failed: {summary}")
    return summary
