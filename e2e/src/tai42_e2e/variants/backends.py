"""Backend variant adapters (arq, rq, celery)."""

from __future__ import annotations

import abc
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import httpx
from tai42_kit.backend import DRAIN_MARGIN_SECONDS, BackendDispatchSettings

from tai42_e2e.rabbitx import RabbitAdmin, broker_url_for, broker_user
from tai42_e2e.topology import Infra, InfraUnavailableError, StackResources
from tai42_e2e.variants.census import BrokerLease

if TYPE_CHECKING:
    from tai42_e2e.settings import HarnessSettings

# The default of the dispatch job budget (``task_timeout``), the wait rq and celery size
# their drain bound to.
_DEFAULT_TASK_TIMEOUT_SECONDS = BackendDispatchSettings.model_fields["task_timeout"].default
# The default of arq's ``job_completion_wait``, the warm-drain window arq sizes its drain
# bound to.
_DEFAULT_ARQ_JOB_COMPLETION_WAIT_SECONDS = 300


def _no_env(res: StackResources) -> dict[str, str]:
    return {}


@dataclass(frozen=True)
class LivenessProcess:
    """One more ``tai backend <args>`` process a liveness stack runs: a process shape whose
    liveness reporting differs from the plain worker's, with the env it needs beside the
    stack's own, built from the stack's resources."""

    args: list[str]
    env: Callable[[StackResources], dict[str, str]] = _no_env


@dataclass(frozen=True)
class GreenPoolWorker:
    """One worker that runs its jobs on a green pool: its ``tai backend <args>``, serving only the
    queue named after its pool, and how many jobs it runs at once."""

    args: list[str]
    jobs_at_once: int


class BackendVariant(abc.ABC):
    """One Backend plugin: the manifest ``backend_module`` string, the feature
    env pointing it at a stack's isolated resources, and its process model. The
    live-fleet census is NOT here — it reads the app-owned bus (:func:`bus_census`),
    the same for every backend."""

    name: str
    module: str
    # The Backend class + defining module the ``/api/backend`` identity door reports
    # for this plugin (the door names the REGISTERED class, which lives in the
    # plugin's implementation module, not necessarily its package root).
    provider_class: str
    provider_module: str

    # The env key of the settings queue every worker without a label serves.
    queue_name_env: str

    # Whether the backend's store holds a paused schedule.
    holds_paused_schedules: bool = True

    @abc.abstractmethod
    def feature_env(self, res: StackResources) -> dict[str, str]:
        """The backend plugin's env group, pointed at this stack's resources."""

    def infra_check(self, settings: HarnessSettings) -> None:
        """Extra reachability beyond the shared Redis + Postgres. The default is
        a no-op (Redis-only backends); overridden where a backend needs its own
        broker, raising :class:`InfraUnavailableError` with the compose hint."""
        return

    def allocate_broker(self, infra: Infra, stack_id: str) -> BrokerLease | None:
        """Reserve this stack's isolated broker resource. The default backend
        rides on the shared Redis and leases nothing (``None``)."""
        return None

    @abc.abstractmethod
    def extra_backend_processes(self) -> list[list[str]]:
        """The extra ``tai backend <args>`` invocations a ``run_backend`` stack
        must spawn alongside the worker — each one a separate process the boot
        engine gives its own ProcessHandle, log capture, and teardown leak-reap.

        Empty (``[]``) is the explicit "the worker hosts everything" answer, not a
        default escape hatch: arq's recurring scheduler is a self-rescheduling
        queue job the worker runs, whereas celery's RedBeat and rq's rq-scheduler
        each need their own long-lived process before a ``schedule_task`` schedule
        can ever fire."""

    def beat_window_seconds(self) -> float | None:
        """The longest the stack's beat may take to stop once asked, the sleep between its passes;
        ``None`` where the backend runs no beat process."""
        return None

    def beat_lock_key(self, res: StackResources) -> str | None:
        """The key on the stack's Redis the running beat holds against a second one; ``None``
        where the backend runs no beat process."""
        return None

    def liveness_processes(self) -> dict[str, LivenessProcess]:
        """The process shapes, by name, that report their liveness in a way the plain worker
        does not: a stack with ``liveness_processes`` on runs each as ``backend-<name>``. The
        default is none: the plain worker and the extras cover every shape of this backend."""
        return {}

    def green_pool_workers(self) -> dict[str, GreenPoolWorker]:
        """Each worker that runs its jobs on a green pool, by pool, each serving only the queue
        named after its pool. The default is none: the backend's workers run no green pool."""
        return {}

    @abc.abstractmethod
    def queue_worker_args(self, label: str) -> list[str]:
        """The ``tai backend <args>`` of a worker serving only the queue a task sent with
        ``queue=label`` lands on. The caller passes the bare label: arq and RQ derive the
        queue under this stack's settings queue, and Celery's queue lives in this stack's
        own vhost."""

    @abc.abstractmethod
    def task_timeout_env(self, seconds: int) -> dict[str, str]:
        """Env that sets the dispatch job budget to ~``seconds``: it bounds a dispatched
        job (the worker limit and the sync result wait). The worker-crash spec sets it
        low so a job orphaned by a SIGKILLed worker surfaces a bounded, observable
        terminal instead of blocking on the multi-minute production default."""

    @abc.abstractmethod
    def drain_seconds(self, env: Mapping[str, str]) -> float:
        """The drain bound the backend declares for a worker run with ``env``: the wait it
        lets in-flight work finish within, plus the engine's teardown margin."""

    # The tool-run status an in-flight job reaches when the ``tai backend worker`` process
    # group is SIGKILLed under it. The invariant is always a bounded, loud terminal, never
    # an eternal ``running``, but the concrete outcome is a property of each backend's
    # process model, so each variant declares its own and the spec asserts exactly that.
    crashed_run_terminal: str

    # The process that executes a dispatched job on this stack's plain worker: the worker
    # process itself, or a child the worker forks per job. A config reload that re-imports
    # the manifest modules waits out a job running in the reloading process (its fork-gate
    # job span), so on a ``"worker"`` engine the recycle that reload owes finds no job in
    # flight; on a ``"child"`` engine the reload goes ahead while the child runs, and the
    # leaving worker's graceful stop waits the child out.
    job_process: Literal["worker", "child"]


class ArqVariant(BackendVariant):
    name = "arq"
    queue_name_env = "ARQ_QUEUE_NAME"
    module = "tai42_backend_arq"
    provider_class = "ArqBackend"
    provider_module = "tai42_backend_arq.backend"
    # The worker process itself executes the job, so killing its process group
    # orphans the job: no in-worker monitor survives to fail it, the sync_task result
    # wait times out at ``task_timeout``, and the run is recorded failed.
    crashed_run_terminal = "failed"
    job_process = "worker"

    def feature_env(self, res: StackResources) -> dict[str, str]:
        # The logical DB isolates co-tenant stacks, but a DB index re-leased while a
        # leaked worker still consumes it would let that orphan dequeue this stack's
        # ``tool_execution`` jobs off the shared default queue key. Namespacing the
        # queue by the same per-stack token as the bus keeps each worker on its own.
        # One connection retry runs every worker and enqueue command through the
        # backend's composed connection settings and their logged retry.
        return {
            "ARQ_REDIS_URL": res.redis_url,
            "ARQ_QUEUE_NAME": f"{res.bus_namespace}:arq:queue",
            "ARQ_RETRY_ATTEMPTS": "1",
        }

    def extra_backend_processes(self) -> list[list[str]]:
        # arq's recurring scheduler is the self-rescheduling ``task_scheduler``
        # queue job the worker runs, so a schedule fires without any extra process.
        return []

    def queue_worker_args(self, label: str) -> list[str]:
        return ["worker", "--queue", label]

    def task_timeout_env(self, seconds: int) -> dict[str, str]:
        return {"ARQ_TASK_TIMEOUT": str(seconds)}

    def drain_seconds(self, env: Mapping[str, str]) -> float:
        # arq lets in-flight jobs finish within its ``job_completion_wait``, not its job budget.
        wait = env.get("ARQ_JOB_COMPLETION_WAIT", _DEFAULT_ARQ_JOB_COMPLETION_WAIT_SECONDS)
        return float(wait) + DRAIN_MARGIN_SECONDS


class RqVariant(BackendVariant):
    name = "rq"
    queue_name_env = "RQ_QUEUE_NAME"
    holds_paused_schedules = False
    module = "tai42_backend_rq"
    provider_class = "RqBackend"
    provider_module = "tai42_backend_rq.backend"
    # RQ runs each job in a work-horse child in its OWN process group (``os.setpgrp``),
    # outside the worker master's group: killing the master leaves the horse running, it
    # finishes the job and writes the result, and the run is recorded succeeded.
    crashed_run_terminal = "succeeded"
    # The plain worker's default prefork pool runs each job in that work-horse child.
    job_process = "child"

    def feature_env(self, res: StackResources) -> dict[str, str]:
        # Same reasoning as arq: namespace the RQ queue by the per-stack token so a
        # leaked worker on a re-leased DB index cannot consume this stack's jobs.
        # One connection retry, as for arq, covers the worker, the beat and the enqueue side.
        return {
            "RQ_REDIS_URL": res.redis_url,
            "RQ_QUEUE_NAME": f"{res.bus_namespace}:default",
            "RQ_RETRY_ATTEMPTS": "1",
        }

    def extra_backend_processes(self) -> list[list[str]]:
        # ``schedule_task`` recurring jobs only reach the queue when the ``rqscheduler``
        # daemon moves them (the worker's own ``with_scheduler`` covers only one-shot
        # ``enqueue_at`` jobs). ``tai backend beat`` runs that daemon; ``-i 1`` polls once
        # a second so a short-interval schedule fires promptly.
        return [["beat", "-i", "1"]]

    def beat_window_seconds(self) -> float:
        return 1.0

    def beat_lock_key(self, res: StackResources) -> str:
        return "rq:scheduler_lock"

    def liveness_processes(self) -> dict[str, LivenessProcess]:
        # ``solo`` runs each job in the worker process itself: a monitor thread reports the
        # worker's progress while the job runs, up to the job budget. It serves its own queue.
        return {"solo": LivenessProcess(["worker", "--pool", "solo", "--queue", "solo"])}

    def green_pool_workers(self) -> dict[str, GreenPoolWorker]:
        # The gevent pool's worker is patched before anything else is imported, so ``tai backend
        # worker`` restarts itself once, in place, through that patch. It runs one job at a time
        # on its own queue, its jobs' coroutines on the process's event loop.
        return {
            "gevent": GreenPoolWorker(
                ["worker", "--pool", "gevent", "--queue", "gevent"],
                jobs_at_once=1,
            )
        }

    def queue_worker_args(self, label: str) -> list[str]:
        return ["worker", "--queue", label]

    def task_timeout_env(self, seconds: int) -> dict[str, str]:
        return {"RQ_TASK_TIMEOUT": str(seconds)}

    def drain_seconds(self, env: Mapping[str, str]) -> float:
        return float(env.get("RQ_TASK_TIMEOUT", _DEFAULT_TASK_TIMEOUT_SECONDS)) + DRAIN_MARGIN_SECONDS


class CeleryVariant(BackendVariant):
    name = "celery"
    queue_name_env = "CELERY_QUEUE_NAME"
    module = "tai42_backend_celery"
    provider_class = "CeleryBackend"
    provider_module = "tai42_backend_celery.core.backend"
    # The prefork child executing the job lives in the worker's process group, so
    # killing the group takes the job with it: the sync_task result wait times out at
    # ``task_timeout`` and the run is recorded failed.
    crashed_run_terminal = "failed"
    # The plain worker's prefork pool runs each job in a pool child.
    job_process = "child"

    def feature_env(self, res: StackResources) -> dict[str, str]:
        broker_url = self._require_broker(res)
        # The task queue rides a per-stack RabbitMQ vhost (``allocate_broker``), so
        # tool_execution is already isolated and reaped with the lease — no queue
        # rename is needed. Result records key on unique task ids. The one shared
        # Redis structure is RedBeat's schedule store on the logical DB, so its key
        # prefix is namespaced by the per-stack token to stop a leaked beat on a
        # re-leased DB from firing this stack's schedules. One connection retry runs
        # the RedBeat store and the Redis result backend through their logged retry;
        # the broker is RabbitMQ, which keeps celery's own retries.
        return {
            "CELERY_BROKER_URL": broker_url,
            "CELERY_RESULT_BACKEND": res.redis_url,
            "CELERY_REDBEAT_REDIS_URL": res.redis_url,
            "CELERY_REDBEAT_KEY_PREFIX": f"{res.bus_namespace}:redbeat:",
            "CELERY_REDBEAT_RETRY_ATTEMPTS": "1",
            "CELERY_RESULT_BACKEND_RETRY_ATTEMPTS": "1",
        }

    def infra_check(self, settings: HarnessSettings) -> None:
        admin = RabbitAdmin(settings.rabbitmq_management_url, timeout=settings.boot_timeout)
        try:
            admin.check_reachable()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != httpx.codes.UNAUTHORIZED:
                raise InfraUnavailableError(f"RabbitMQ management API failed ({exc}).") from exc
            # The broker creates the conf's user only into an empty data directory, which the image keeps
            # on an anonymous volume that a plain recreate carries over; a new volume reads the conf afresh.
            raise InfraUnavailableError(
                f"RabbitMQ refused the harness user {admin.user!r} ({exc}). Either the harness RabbitMQ URLs carry a "
                "user or password the broker does not have — set them to the user and password of "
                "deploy/rabbitmq/rabbitmq.conf — or "
                "the broker keeps the users of its first boot; then recreate it with a fresh data volume so it "
                "reads that conf: "
                "`docker compose --profile celery up -d --force-recreate --renew-anon-volumes rabbitmq`."
            ) from exc
        except Exception as exc:
            raise InfraUnavailableError(
                f"RabbitMQ not reachable ({exc}). Start it with `docker compose --profile celery up -d`."
            ) from exc

    def allocate_broker(self, infra: Infra, stack_id: str) -> BrokerLease | None:
        settings = infra.settings
        admin = RabbitAdmin(settings.rabbitmq_management_url, timeout=settings.boot_timeout)
        vhost = f"tai42_e2e_{stack_id}"
        admin.create_vhost(vhost, user=broker_user(settings.rabbitmq_url))
        return BrokerLease(broker_url=broker_url_for(settings.rabbitmq_url, vhost), admin=admin, vhost=vhost)

    def extra_backend_processes(self) -> list[list[str]]:
        # RedBeat schedules only fire while a beat process runs; ``tai backend
        # beat`` starts it (RedBeat reads CELERY_REDBEAT_REDIS_URL from the env).
        # ``--max-interval 2`` bounds the beat loop so a schedule created after
        # beat starts is picked up within ~2s rather than the 60s conf default.
        return [["beat", "--max-interval", "2"]]

    def beat_window_seconds(self) -> float:
        return 2.0

    def beat_lock_key(self, res: StackResources) -> str:
        return f"{res.bus_namespace}:redbeat::lock"

    def liveness_processes(self) -> dict[str, LivenessProcess]:
        # ``solo`` runs each job on the worker's own loop thread, so the job reports the
        # worker's progress itself. ``embedded-beat`` embeds a beat (``-B``) that reports
        # into its own file, read by the worker's tick. Each serves its own queue under its
        # own node name. The embedded beat keeps its RedBeat store apart from the stack's
        # beat, so the two never contend for the one RedBeat lock, and its loop interval
        # short, so the promise each tick makes is short.
        return {
            "solo": LivenessProcess(["worker", "-P", "solo", "--queue", "solo", "-n", "solo@%h"]),
            "embedded-beat": LivenessProcess(
                ["worker", "-B", "--queue", "embedded", "-n", "embedded@%h"],
                env=self._embedded_beat_env,
            ),
        }

    def green_pool_workers(self) -> dict[str, GreenPoolWorker]:
        # A green pool's worker is patched before anything else is imported, so ``tai backend
        # worker`` restarts itself once, in place, through that patch. Each runs two jobs at a
        # time on its own queue under its own node name.
        return {
            pool: GreenPoolWorker(
                ["worker", "-P", pool, "-c", "2", "--queue", pool, "-n", f"{pool}@%h"],
                jobs_at_once=2,
            )
            for pool in ("gevent", "eventlet")
        }

    def queue_worker_args(self, label: str) -> list[str]:
        # A second Celery worker on one host needs its own node name beside the default one.
        return ["worker", "--queue", label, "-n", f"{label}@%h"]

    def task_timeout_env(self, seconds: int) -> dict[str, str]:
        return {"CELERY_TASK_TIMEOUT": str(seconds)}

    def drain_seconds(self, env: Mapping[str, str]) -> float:
        return float(env.get("CELERY_TASK_TIMEOUT", _DEFAULT_TASK_TIMEOUT_SECONDS)) + DRAIN_MARGIN_SECONDS

    @staticmethod
    def _embedded_beat_env(res: StackResources) -> dict[str, str]:
        return {
            "CELERY_REDBEAT_KEY_PREFIX": f"{res.bus_namespace}:redbeat-embedded:",
            "CELERY_BEAT_MAX_LOOP_INTERVAL": "2",
        }

    @staticmethod
    def _require_broker(res: StackResources) -> str:
        if res.broker_url is None:
            raise RuntimeError("celery variant requires a per-stack broker_url; allocate_broker must run first")
        return res.broker_url


BACKENDS: dict[str, BackendVariant] = {"arq": ArqVariant(), "celery": CeleryVariant(), "rq": RqVariant()}
