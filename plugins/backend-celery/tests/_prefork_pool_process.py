"""A real prefork worker in a process of its own, whose pool is turned over once: :func:`run_prefork_pool`.

The worker consumes from a Redis stand-in served over TCP by one more process, so its pool runs on the
worker's event loop, as on a real Redis. The stand-in answers in RESP3 whatever a client asks for, so
the worker's connections speak it. The turnover is the worker runtime's, registered as its build
registers it. The process prints one JSON line of what the pool held; it runs apart from the test
process because a worker's state and signals are process-wide and its children are forked from it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

_SERVER = """
import sys

from fakeredis import TcpFakeServer

server = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
print(server.server_address[1], flush=True)
server.serve_forever()
"""

_WORKER = """
import json
import os
import signal
import sys
import threading
import time

root, url, children, busy, budget = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), float(sys.argv[5])
resp3 = url + "?protocol=3"
os.environ.update(CELERY_BROKER_URL=url, CELERY_RESULT_BACKEND=resp3, CELERY_REDBEAT_REDIS_URL=resp3)
sys.path.insert(0, root)
import tests.conftest

from redis import Connection
from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.backend import CeleryWorkerRuntime
from tai42_backend_celery.core.redis_seam import KitRedisChannel

BOUND = 20.0


class Resp3Connection(Connection):
    def __init__(self, **options):
        super().__init__(**{**options, "protocol": 3})


KitRedisChannel.connection_class = Resp3Connection


@celery_app.task(name="tests.hold")
def hold(started, release):
    with open(started, "w") as file:
        file.write(str(os.getpid()))
    deadline = time.monotonic() + BOUND
    while not os.path.exists(release) and time.monotonic() < deadline:
        time.sleep(0.05)
    with open(started + ".ended", "w") as file:
        file.write(str(os.getpid()))


def wait_for(condition):
    deadline = time.monotonic() + BOUND
    while not condition():
        if time.monotonic() > deadline:
            raise RuntimeError("the worker did not get there in time")
        time.sleep(0.05)


def read_pid(path):
    wait_for(lambda: os.path.exists(path) and os.path.getsize(path))
    with open(path) as file:
        return int(file.read())


turnover = CeleryWorkerRuntime.from_args([])._turnover
turnover.register()
worker = celery_app.Worker(
    pool="prefork",
    concurrency=children,
    without_gossip=True,
    without_mingle=True,
    without_heartbeat=True,
    redirect_stdouts=False,
    loglevel="ERROR",
    quiet=True,
)
threading.Thread(target=worker.start, daemon=True).start()
pids = lambda: [process.pid for process in list(worker.pool._pool._pool)]
out = {"failure": None}
try:
    wait_for(turnover._worker_ready.is_set)
    marks = [os.path.join(sys.argv[6], f"job-{n}") for n in range(busy)]
    release = os.path.join(sys.argv[6], "release")
    for mark in marks:
        hold.delay(mark, release)
    out["busy"] = [read_pid(mark) for mark in marks]
    out["before"] = pids()
    try:
        turnover.turnover_local_pool("a_changed_tool", budget)
    except RuntimeError as failure:
        out["failure"] = str(failure)
    out["confirmed"] = pids()
    open(release, "w").close()
    out["job_ran_on"] = [read_pid(mark + ".ended") for mark in marks]
    if out["failure"] is None:
        wait_for(lambda: len(pids()) == children and not set(pids()) & set(out["busy"]))
    out["after_the_job"] = pids()
    print(json.dumps(out), flush=True)
finally:
    for pid in pids():
        os.kill(pid, signal.SIGKILL)
    os._exit(0)
"""


def run_prefork_pool(marks: Path, *, children: int, busy: int, budget: float) -> dict[str, Any]:
    """Turn over the pool of a worker of ``children`` children, ``busy`` of them in a job, within ``budget`` seconds.

    ``marks`` is an empty directory the jobs write in. Returns the pool's pids ``before`` the turnover, once
    it is ``confirmed`` and ``after_the_job`` has ended, the pids that were ``busy`` and that each
    ``job_ran_on`` to its end, and the turnover's ``failure``, ``None`` for a pool that turned over.
    """
    server = subprocess.Popen([sys.executable, "-c", _SERVER], stdout=subprocess.PIPE, text=True)
    try:
        assert server.stdout is not None
        url = f"redis://127.0.0.1:{int(server.stdout.readline())}/0"
        root = str(Path(__file__).resolve().parents[1])
        done = subprocess.run(
            [sys.executable, "-c", _WORKER, root, url, str(children), str(busy), str(budget), str(marks)],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    finally:
        server.kill()
        server.communicate()
    assert done.stdout, done.stderr
    return json.loads(done.stdout.splitlines()[-1])
