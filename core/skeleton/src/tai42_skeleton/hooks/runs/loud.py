"""The loud path of a hook run held as failed: a log, the notice of the failure, the platform event.

A failed run is held until an operator retries or discards it, so its failure is surfaced on every
channel a deployment watches.
"""

from __future__ import annotations

import logging
from typing import Any

from .metrics import hook_run_metrics
from .models import COMMITTED_CLAIMS, HookRun

logger = logging.getLogger(__name__)

# The platform-event topic emitted when a hook run is held as failed; a deployment wires its own hook on it.
HOOK_RUN_FAILED_EVENT_TOPIC = "hooks_run_failed"


async def report_failed(run: HookRun) -> None:
    """Report ``run``, now failed: ERROR log, the notice about its hook, the platform event.

    The event is itself kept as hook runs, accepted with the run's own ``monitoring_disabled``. A
    failed run whose own topic is the failed-run topic sends no further event, so a failing hook
    on that topic never feeds itself.
    """
    hook_run_metrics().failed.inc()
    error = run.last_error or ""
    acted_ids = list(run.acted_ids)
    intent = "" if run.claim_intent is None else f" claim_intent={run.claim_intent.to_json()}"
    logger.error(
        "hook run %s (%s on %s) failed after %d attempt(s) [%s], acted=%s %s: %s%s",
        run.id,
        run.hook,
        run.topic,
        run.attempts,
        run.last_error_kind,
        run.acted,
        acted_ids,
        error,
        intent,
    )
    ways_on = "discarded" if run.acted in COMMITTED_CLAIMS else "retried or discarded"
    await notify_failed_run(
        f"A hook run failed and is held until it is {ways_on}. Run {run.id}, hook {run.hook} "
        f"on {run.topic}, {run.attempts} attempt(s), acted={run.acted or '-'}: {error}",
        run,
    )
    if run.topic == HOOK_RUN_FAILED_EVENT_TOPIC:
        return
    payload: dict[str, Any] = {
        "run_id": run.id,
        "topic": run.topic,
        "hook": run.hook,
        "attempts": run.attempts,
        "acted": run.acted,
        "acted_ids": acted_ids,
        "error_kind": run.last_error_kind,
        "error": error,
    }
    from . import runtime

    try:
        await runtime.manager().on_event(
            topic=HOOK_RUN_FAILED_EVENT_TOPIC, payload=payload, monitoring_disabled=run.monitoring_disabled
        )
    except Exception:
        logger.exception("hook run %s: the %r event could not be kept", run.id, HOOK_RUN_FAILED_EVENT_TOPIC)


async def notify_failed_run(message: str, run: HookRun) -> None:
    """Write ``message`` as the platform's notice about ``run``'s hook; a feed that cannot take it is logged, counted.

    The notice is deployment-wide and about the hook, so the hook's owner as it stands now reads
    it too; a hook removed since the run, or whose owner cannot be read, names no owner.
    """
    from tai42_contract.hooks import HOOK_KIND

    from tai42_skeleton.channels.notifications_sink import NotificationSubject, record_notification
    from tai42_skeleton.interactions.settings import interactions_store_configured

    from . import runtime

    if not interactions_store_configured():
        logger.error("hook runs: no notification feed is configured to tell of failed hook run %s", run.id)
        hook_run_metrics().notify_failures.inc()
        return
    owner: str | None = None
    try:
        hook = (await runtime.manager().list_hooks_by_topic(run.topic)).get(run.hook)
        owner = hook.owner if hook is not None else None
    except Exception:
        # The notice is still written for the deployment-wide feed, unless the write itself fails;
        # only the owner's own copy is lost.
        logger.exception(
            "hook runs: the owner of hook %r could not be read for the notice of failed hook run %s", run.hook, run.id
        )
        hook_run_metrics().notice_reader_lookup_failures.inc()
    try:
        await record_notification(message, subject=NotificationSubject.record(HOOK_KIND.key, run.hook, owner=owner))
    except Exception:
        logger.exception("hook runs: the notice of failed hook run %s could not be written", run.id)
        hook_run_metrics().notify_failures.inc()
