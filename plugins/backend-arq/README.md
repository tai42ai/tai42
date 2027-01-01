# tai42-backend-arq

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

An [arq](https://arq-docs.helpmanual.io/) execution backend for the TAI
ecosystem. It implements the `tai42_contract.backend.Backend` surface — the worker
runtime (`launch`) — and layers the platform's background-execution features
over arq: queued and awaited tool runs, recurring schedules (interval or
crontab) with export/import backup, and result-chaining callbacks. Fleet
propagation of config changes is not this backend's concern: a backend-runtime
process receives fleet ops through the app's own internal worker bus, exactly
like a serving HTTP worker.

## The TAI ecosystem

TAI is an open-source runtime for MCP tools, agents, and workflows. An
execution `Backend` is "how work runs beyond the request" — a pluggable
strategy the runtime uses to queue tool executions on a worker fleet. Fanning
control operations (manifest updates, config/tool/MCP reloads) out across every
worker is the skeleton's worker bus, not the backend — a backend-runtime process
just joins that bus like any other worker. This package is one such backend (arq
over Redis); any package
can back the same contract, so this repo is this provider's own full doc home,
and the documentation site covers the platform-level story:

- Backend concept: https://docs.tai42.ai/concepts/backends
- Writing a backend (section of the backend concept): https://docs.tai42.ai/concepts/backends#writing-a-backend
- Plugin catalog: https://docs.tai42.ai/plugins

Its only tai-* dependencies are `tai42-contract` (the `Backend` ABC,
`CallbackSchema`, `Manifest`, and the `tai42_app` handle) and `tai42-kit[jq]`
(settings base, schedule normalization, signature helpers, jq). Beyond those it
depends on the broker stack — `arq`, `croniter`, `meteorjson`, `makefun`, `click` —
plus `fastmcp` (the platform's tool substrate) and `pydantic` /
`pydantic-settings` / `pydantic-core`.

## Install

Requires **Python 3.13+**. Install from PyPI into the environment that runs the
server:

```bash
uv add tai42-backend-arq
```

Or from source — clone this repo and add it as an editable dependency; the
`tai42-*` dependencies resolve in-tree from the workspace.

```bash
git clone https://github.com/tai42ai/tai42   # next to your app checkout
cd /path/to/your/app
uv add --editable ../tai42/plugins/backend-arq
```

## Discovery

The host discovers this backend by **importing its package** — importing
`tai42_backend_arq` registers everything through the global `tai42_app` handle as
a side-effect (there is no entry-point): the `ArqBackend`
(`@tai42_app.backends.register_backend`), the `backend_*` tool surface, the
`sync_task` / `schedule_task` / `async_task` BACKEND-kind tool extensions. The
enqueue side (enqueues, job status and results, schedule hashes) runs over the
platform's pooled Redis client, so its connections are pooled per configuration
generation and closed when that generation retires. Name the package in your
manifest's `backend_module` field:

```yaml
backend_module: tai42_backend_arq
```

A config that registers a task backend also needs the worker bus and a shared
hooks registry: `tai serve`, `tai backend`, a config reload and a config write all
refuse it unless `TAI_BUS_REDIS_URL` and `HOOKS_REDIS_URL` are set (each falls back
to `TAI_DEFAULT_REDIS_URL`). The backend process matches the events it raises
against its own hooks registry, so an in-memory one would run none of the hooks
registered through the server.

Start a worker through the host's backend CLI; everything after `worker` is
this backend's own option surface (see `tai42_backend_arq.worker.worker_options`):

```bash
tai backend worker --max-jobs 10
```

## Configuration

Settings are read from the `ARQ_` environment group (see `ArqSettings`):

| Env var                      | Default                    | Purpose                                                                                                                                                                                                                                                                                                                        |
| ---------------------------- | -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ARQ_REDIS_URL`              | `redis://localhost:6379/0` | Redis connection for the queue and schedules                                                                                                                                                                                                                                                                                   |
| `ARQ_REDIS_MAX_CONNECTIONS`  | —                          | Optional cap on the pool's connections                                                                                                                                                                                                                                                                                         |
| `ARQ_QUEUE_NAME`             | `arq:queue`                | The arq queue key the host enqueues to and a worker started without `--queue` consumes; a `--queue <label>` worker consumes `<ARQ_QUEUE_NAME>.<label>`. Every process of one stack sets the same value. Stacks sharing one Redis DB set distinct values, and no stack's value is another stack's value followed by `.<label>`. |
| `ARQ_RETRY_ATTEMPTS`         | `0`                        | Times a failed Redis connect or command is retried, each retry logged as a warning; `0` makes one attempt. A refused password is raised at once, never retried                                                                                                                                                                 |
| `ARQ_RETRY_ON_TIMEOUT`       | `false`                    | With `ARQ_RETRY_ATTEMPTS` at `0`, retry a timed-out command once at once                                                                                                                                                                                                                                                       |
| `ARQ_SOCKET_TIMEOUT`         | —                          | Seconds a Redis command may wait on its socket; redis-py's default when unset                                                                                                                                                                                                                                                  |
| `ARQ_SOCKET_CONNECT_TIMEOUT` | `1`                        | Seconds a Redis connect may take                                                                                                                                                                                                                                                                                               |
| `ARQ_CALLBACK_TIMEOUT`       | `5`                        | Seconds a callback job waits for its predecessor to complete                                                                                                                                                                                                                                                                   |
| `ARQ_MANIFEST_KEY`           | `MANIFEST_KEY`             | Name of the env var the host exports the manifest under for worker processes                                                                                                                                                                                                                                                   |
| `ARQ_TASK_TIMEOUT`           | `300`                      | The dispatch job budget in seconds: the longest a job may run on the worker (the `--job-timeout` default), and how long a synchronous branch tool waits for its queued job's result. The run is cut shortly before it, to handle its own failure.                                                                              |
| `ARQ_TOOL_NAME_ARG`          | `backend_tool_name`        | kwargs key carrying the target tool name into a queued execution                                                                                                                                                                                                                                                               |

`ARQ_MANIFEST_KEY` is the one value the host holds too, as its own
`BACKEND_MANIFEST_KEY`: the two must agree, so change them together.
`ARQ_TASK_TIMEOUT` and `ARQ_TOOL_NAME_ARG` are this backend's alone. Every
process of one stack, the server that enqueues and the workers, sets the same
`ARQ_TOOL_NAME_ARG` and the same `ARQ_QUEUE_NAME`: the server enqueues to that
queue and records every labelled queue under `<ARQ_QUEUE_NAME>:queues`, and each
worker consumes it or a queue derived from it.

`ARQ_REDIS_URL` and `ARQ_REDIS_MAX_CONNECTIONS` fall back to the shared
`TAI_DEFAULT_REDIS_URL` / `TAI_DEFAULT_REDIS_MAX_CONNECTIONS` when unset.

Every Redis connection of this backend — the enqueue side and the worker — is
built from these settings. The worker's connect at start follows
`ARQ_RETRY_ATTEMPTS`, so with the default `0` a worker started before Redis is
reachable fails at once. A running worker rides a Redis outage only within that
same retry: arq's poll loop has no reconnect of its own, so an outage longer
than the retry ends the worker.

Worker CLI options (after the `worker` subcommand): `--redis-url` (defaults to
`ARQ_REDIS_URL`; the other connection settings still apply), `--burst`, `--keep-result` (the
seconds the result of a finished task is kept, default `3600`; see below), `--queue
LABEL` (consume `<ARQ_QUEUE_NAME>.<label>` instead of `ARQ_QUEUE_NAME`; one label per
worker, letters, digits, `_` or `-`; any other value is refused before the worker
starts), `--max-jobs` (default `10`), `--job-timeout` (defaults to `ARQ_TASK_TIMEOUT`),
`--poll-delay` (default `0.5`), `--health-check-interval` (default `60`). The worker
runs with arq's `allow_abort_jobs` enabled — task cancellation and schedule
replace/delete rely on abort processing.

With `--keep-result 0` no result is kept: a callback fails, a wait for a result
finds none though the task succeeded, a cancel of a running task cannot be
confirmed, and the list of failed tasks stays empty; so `0` is for a worker whose
jobs use none of these. Schedules work with it.

A dispatched tool runs once: the backend never retries a tool body. Trying a
failed call once more is the platform's, by the `retry` choice of the record that
names the tool; a dispatched tool runs at that choice's default, which tries again
only where the tool was never reached. arq takes a job up again when its
run was cut: after a worker died inside it (once the job's in-progress key
expires, `--job-timeout` plus 10 seconds) and after a cold stop cancelled it.
That second pickup never runs the body: the job ends failed, and a caller
reading its result gets `TaskFailedError` (a `sync_task` wait, the contract's
`TaskRunCutError` from it) with the type `JobRunCutError` and the detail
`JobRunCutError('the run was cut (its worker died or was stopped mid-run) and is not run again')`
(the same detail `backend_list_failed_tasks` lists). The schedule driver is the one exception:
a later pickup of a cut schedule run never fires its tool again, it only moves
the schedule on to its next run.

## Liveness

`tai backend worker` reports each pass of arq's poll loop into a liveness file
at `TAI_BACKEND_LIVENESS_PATH`, promising the next pass within `--poll-delay`.
`tai42-backend-probe` (shipped with `tai42-kit`) run in the worker's environment
exits 0 while that promise is not overdue by more than
`TAI_BACKEND_LIVENESS_GRACE` seconds, and 1 otherwise; point the orchestrator's
exec liveness probe at it. Jobs run as tasks on the same loop, so the passes go
on while jobs run; a job that blocks the loop stops them, and the probe then
reports not alive. The worker removes the file when it exits. Each worker on one
filesystem needs its own `TAI_BACKEND_LIVENESS_PATH`.

The worker forks no child. Its jobs run as coroutines on the loop a config
reload rebuilds on, and a sync tool a job runs off the loop goes on running
while that loop is busy, so each job that runs manifest code (`tool_execution`,
`callback_job`) holds the fork gate for its whole run, as the in-process pools
of the other backends do. The schedule driver `task_scheduler` runs platform
code only and holds none, so a reload never waits on it. A reload that re-imports the
manifest modules waits for the running jobs first, up to 30s, and past that logs an
error and goes ahead. A job that arrives while a reload is pending starts after it,
waiting up to 120s without holding up the loop. A job waiting on a config reload's lock
does not hold that reload up.

Code a job runs may still fork: a tool that starts a `multiprocessing` child, or
a `subprocess` with a `preexec_fn`. The worker installs the kit's fork guard
(an `os.register_at_fork` hook) at its build, as the other backends' workers do,
so every child forked that way resets the fork-gate state it inherited and shuts
down the monitoring writer it inherited (the vendor client's background threads
do not survive `fork()`), then rebuilds a clean client lazily. A fork from inside
a job nests in that job's span. A fork on another thread outside any job waits
for a running re-import to finish, up to 120s, and reports no progress while it
waits: the worker's poll loop runs on the event loop, which that wait does not
hold up, so the liveness file tracks the loop's own passes alone. A fork on the
loop's own thread never waits, since waiting would block the loop. A
`subprocess` started without a `preexec_fn` runs no fork hooks and no Python
before it execs, so nothing applies to it.

## Fleet ops

Config-change propagation across the worker fleet (manifest updates,
config/tool/MCP reloads) is the app's own internal worker bus, not a backend
concern — a backend-runtime process receives those ops through the app's bus
subscription exactly like a serving HTTP worker. See the skeleton's worker-bus
concept: https://docs.tai42.ai/concepts/worker-bus

## Schedules

Recurring runs live in per-schedule Redis hashes (`<ARQ_QUEUE_NAME>:schedule:{name}`)
driven by a self-rescheduling `task_scheduler` job. That job starts the run and ends:
it holds no worker slot while the run goes on and never reads its result. A schedule's
runs still follow one another: an interval's runs that come while its last run goes on
start one after another when it ends; once the next of them is more than a minute late
they are passed over, as a crontab's are. A startup watchdog restarts schedules whose
pending job was lost, at their next run or at once where that has passed; a resume
restarts such a schedule too, making up no run. The schedule tools
(`backend_list_schedules` — the contract's `ScheduleListRow`: `name` / `target_kind` /
`target_name` / `cadence` / `paused` / `next_run_at_ts` / `next_run_at_iso` / `error`,
the schedule's ownership fields `enabled` / `owner` / `visibility` / `shared_with` /
`runs_as` / `runs_as_fingerprint` / `transferred_by` / `transferred_at`, never the
stored arguments —, `backend_get_schedule` — the contract's `ScheduleDetail`: the row
plus `args` and `kwargs` —, `backend_delete_schedule`, `backend_pause_schedule`,
`backend_resume_schedule`, `backend_run_schedule_now`, `backend_schedule_exists`,
`backend_update_schedule`) operate on those hashes, and `backend_import_schedules`
writes the contract's `ScheduleRecord` rows a backup holds (per-row errors surfaced as
`{"index", "name", "error"}`, never swallowed). The import is entered by the platform's
backup restore, which decides each row first; a direct call is refused. A status reply is
`{"status", "name"}`; an update given no change replies `skipped` with `No changes
provided; nothing updated.` A schedule's cadence is the contract's typed
`ScheduleCadence` (`tai42_contract.backend.scheduling`); the hash stores its JSON dump
in the `schedule` field. arq cannot honour a relative interval, so `relative: true` is
refused on create, update and import.

### Upgrading: carry the schedules over

A schedule's hash carries `ARQ_QUEUE_NAME` in its key. A schedule stored under a key
without it (`arq:schedule:{name}`) is not found: it is not listed and does not run.
Let the queued tool jobs finish first: one still queued from before the upgrade, one set for
a later time included, fails after it. Export the schedules before the upgrade and import
them after it:

```bash
# before the upgrade
tai backup export --section schedules > schedules.json
# after the upgrade
tai backup import schedules.json --section schedules
```

Each restored schedule's next run is counted from the import. A change of
`ARQ_QUEUE_NAME` leaves the stored schedules behind in the same way, and the same
two commands carry them over.

### Upgrading: reset the schedule store

The `schedule` field's stored format is the typed cadence. A hash under the stack's
own keys written in the earlier format makes the schedule tools (list, get, update) and
the backup's export raise `ScheduleStoreFormatError` naming the schedule. Such a schedule does nothing: its
next run fails with the same error before its tool starts, and no run is queued
after it. It stays so until you reset the store and re-create the schedules:

```bash
redis-cli --scan --pattern "${ARQ_QUEUE_NAME:-arq:queue}:schedule:*" | tr '\n' '\0' | xargs -0 redis-cli del
```

The pattern is `ArqSettings.arq_schedule_pattern` (`<ARQ_QUEUE_NAME>:schedule:*`): run
the command with the stack's own `ARQ_QUEUE_NAME` set.

## Task execution

The `sync_task` / `async_task` extension branches dispatch the wrapped tool to
the queue via the `tool_execution` job; a `sync_task` wait re-raises a failed
job's stored failure as `TaskFailedError` (aborted jobs included), or, from it, as
the `RunTerminalFailed` the tool's run failed with, its outcome and reply kept, or,
for a job whose run was cut, as `TaskRunCutError`. Task
options exposed on every branch:
`countdown` (defer by seconds), `eta` (ISO datetime; defer until then; a time
already past runs at once),
`expires` (seconds the queued job stays runnable), `queue` (a worker queue
label; see below), and `callback_kwargs` — a
callback schema chained via a `callback_job` that runs over the primary job's
result (jq condition gate, jq expression transform, optional follow-up tool).
The callback job is chained only when the job succeeds, and runs nothing over an
error result its tool answered; a callback job that
finds its predecessor failed, aborted or still unfinished raises. A job that
pauses to ask runs its callback once the paused run ends well, over that end,
as a job of its own.
`schedule_task` registers a recurring schedule (see above).

The worker's log names each job by its id. The line of a tool job's start reads
`→ <job id>:tool_execution([secret])`: the job's arguments, the tool's name among them,
are hidden whole. The line of its end shows the result, cut at 80 characters.

`queue` sends the job to the worker started with `--queue <label>`: a label of
letters, digits, `_` and `-` derives the queue `<ARQ_QUEUE_NAME>.<label>`, and
any other value raises `ValueError` before anything is written. Unset, the job
goes to `ARQ_QUEUE_NAME`. A callback job runs on the same queue as its
predecessor. A job sent to a queue no worker consumes waits: a `sync_task`
raises `TimeoutError` after `ARQ_TASK_TIMEOUT`, and an `async_task` id stays
`queued`. A tool with its own `queue` parameter cannot take a `sync_task` or
`async_task` branch. Schedules carry no queue: the control job and every fire
run on `ARQ_QUEUE_NAME`, so recurring schedules need a worker without a label.

A job does not wait for another job: it chains the next one with
`callback_kwargs`. `sync_task` and `backend_task_result` (given a `timeout`) are
for callers outside a job and raise `RuntimeError` inside one, before anything
is queued; `backend_task_result` with no `timeout` reads the current state and
works anywhere.

## Tools

The kit registers the `backend_*` tool surface over this backend's worker
inspection and schedule store (`tai42_kit.backend.register_inspection_tools`
and `register_schedule_tools`), as tools of `tai42_backend_arq`: each tool takes
the same arguments and gives the same reply shape on every backend, and a tool
or form of it the backend cannot serve raises
`tai42_kit.backend.UnsupportedBackendTool` (a `NotImplementedError`).

Task/worker tools use arq's public `Job` status/result API; a tool given a job
id reads it on the queue that holds it:
`backend_task_status` (arq's status word: `deferred`, `queued`, `in_progress`,
`complete` or `not_found`), `backend_task_result` (timeout-aware; a task's stored
failure re-raises as the `sync_task` wait's does, the `TaskFailedError` carrying the original exception's type,
`repr`, and traceback text — result payloads describe an unserializable value
in a tagged JSON shape the deserializer revives on read; an unfinished task
replies `Task <id> is not ready (status: <status>)`), `backend_cancel_task`
(arq's abort mark, awaited for its outcome: a stored abort replays as arq's
confirmed-abort verdict; stored failures are reported with their detail; inside
a job it requests the abort and returns without waiting. `terminate=True` also
stops a running job; without `terminate` a job that has not started is kept
from running, and a running job is refused with `UnsupportedBackendTool`,
because arq cannot cancel a running job without stopping it; a schedule's own job,
and a job neither on this deployment's queues nor finished on one, is no task: the reply
is `Task <id> not found`, and it is left as it is), `backend_active_tasks` (a flat
job-id-keyed map — arq has no per-worker attribution), `backend_reserved_tasks`
(the ids of the due jobs not started yet, keyed by queue: `ARQ_QUEUE_NAME` and every
labelled queue a task was sent to, an empty queue as `[]`), `backend_scheduled_tasks`
(each job deferred by an `eta` or `countdown`, keyed by job id, across every queue, each
carrying its due time as `next_run_at_ts` and `next_run_at_iso`; a schedule's next run
is `backend_list_schedules`'s), `backend_list_failed_tasks` (failed/aborted results
within the keep-result window, as `{"task_id", "error"}` rows carrying the stored
failure detail). These lists hold the tasks of this deployment's own queues alone, and
never a schedule's own job. arq keeps no per-worker record, so no tool narrows to a
worker: a `worker_name` is refused, and the capabilities arq has no reliable data model
for raise `UnsupportedBackendTool`: `backend_registered_tasks`, `backend_worker_stats`,
`backend_worker_queues`, `backend_ping_worker`, `backend_list_active_workers`.

## Development

```bash
uv venv --python 3.13
uv pip install --no-sources --group dev --editable .
uv run --no-sync pytest --cov --cov-report=term-missing
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
```

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
