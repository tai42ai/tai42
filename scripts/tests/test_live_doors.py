"""The doors of a made-up workspace, found by importing its plugins in a new process."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from _whole_repo_checks.live_doors import backend_jobs, public_plugin_routes

_SPEC = """
spec_version: 1
namespace: sample
name: sample
package: sample
version: 1.0.0
description: A sample.
license: Apache-2.0
contract: '>=1'
categories: [channels]
provides:
  - kind: channel
    name: sample
    module: {package}
    description: A sample.
    routes:
      base: sample
      paths:
        - {{path: /open, methods: [GET, POST], public: true}}
        - {{path: /closed, methods: [GET], public: false}}
"""
_ROUTES = """
from tai42_contract.app import tai42_app

def guard():
    pass

@tai42_app.http.custom_route("/open", methods=[{methods}])
async def opened(request):
    guard()

@tai42_app.http.custom_route("/closed", methods=["GET"])
async def closed(request):
    pass
"""
_JOBS = """
def register_task_branches(*_):
    pass

def register_schedule_tools(*_):
    pass

class Queue:
    task = lambda self, function: function
    enqueue = enqueue_in = worker = lambda *_, **__: None

queue = Queue()

def seam():
    pass

def settings():
    pass

def once(function):
    return function

@queue.task
def decorated():
    seam()

def queued():
    pass

def listed():
    pass

def unrelated():
    pass

register_task_branches(settings)
register_schedule_tools(settings)
queue.enqueue_in(1, queued)
queue.worker(functions=[once(listed)])
"""


def _workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package: str, source: str, spec: str | None = None
) -> Path:
    member = tmp_path / "plugins" / package
    folder = member / "src" / package
    folder.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text('[tool.uv.workspace]\nmembers = ["plugins/*"]\n', encoding="utf-8")
    (member / "pyproject.toml").touch()
    (folder / "__init__.py").write_text(source, encoding="utf-8")
    if spec is not None:
        (folder / "tai-plugin.yml").write_text(spec.format(package=package), encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    monkeypatch.syspath_prepend(str(member / "src"))
    return tmp_path


def test_each_public_route_is_found_once_per_method_with_what_it_reaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "tai42_live_routes"
    root = _workspace(tmp_path, monkeypatch, name, _ROUTES.format(methods='"GET", "POST"'), _SPEC)
    routes = public_plugin_routes(root)
    assert [(route.package, route.method, route.path) for route in routes] == [
        (name, "GET", "/api/sample/open"),
        (name, "POST", "/api/sample/open"),
    ]
    assert {route.reaches for route in routes} == {frozenset({f"{name}.opened", f"{name}.guard"})}
    assert {route.place for route in routes} == {f"plugins/{name}/src/{name}/__init__.py:7"}


def test_a_declared_public_route_no_module_registers_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch, "tai42_live_unregistered", _ROUTES.format(methods='"GET"'), _SPEC)
    with pytest.raises(ValueError, match="no module registers the declared route POST /open"):
        public_plugin_routes(root)


def test_a_route_that_no_function_handles_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = "from tai42_contract.app import tai42_app\nclass Handler:\n    def __call__(self): ...\n"
    source += 'tai42_app.http.custom_route("/open", ["GET", "POST"])(Handler())\n'
    root = _workspace(tmp_path, monkeypatch, "tai42_live_unhandled", source, _SPEC)
    with pytest.raises(TypeError, match=r"no function .* with a source: <tai42_live_unhandled\.Handler"):
        public_plugin_routes(root)


def test_a_tree_with_no_public_route_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _workspace(tmp_path, monkeypatch, "tai42_live_routeless", "")
    with pytest.raises(ValueError, match="no public plugin route"):
        public_plugin_routes(root)
    with pytest.raises(ValueError, match="no backend plugin"):
        backend_jobs(root)


def test_a_job_is_a_task_a_queued_function_or_one_a_worker_is_told_of(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "tai42_live_jobs"
    jobs = backend_jobs(_workspace(tmp_path, monkeypatch, name, _JOBS))
    assert {job.name.removeprefix(f"{name}.") for job in jobs} == {"decorated", "queued", "listed"}
    assert {job.name: job.reaches for job in jobs}[f"{name}.decorated"] == {f"{name}.decorated", f"{name}.seam"}


_GIVEN = """
import {package}.bodies as bodies
from {package}.bodies import NAMED, cron, queue

def register_task_branches(*_):
    pass

def listed():
    pass

def hand_on(delay, *, func):
    def write():
        queue.schedule(delay, func=func)
    write()

register_task_branches()
queue.worker(functions=[listed], cron_jobs=[cron(bodies.by_cron, minute=0)])

class Settings:
    functions: list = [bodies.by_settings]

queue.enqueue(bodies.by_attribute)
queue.enqueue("{package}.bodies.by_path")
queue.enqueue_job("listed")
queue.enqueue_job(bodies.by_own_name.__qualname__)
queue.send_task(NAMED)
hand_on(1, func=bodies.by_parameter)
"""
_BODIES = """
NAMED = "{package}.bodies.by_constant"
cron = lambda *_, **__: None

class Queue:
    enqueue = enqueue_many = enqueue_job = schedule = send_task = worker = lambda *_, **__: None

queue = Queue()

def by_cron(): ...
def by_settings(): ...
def by_attribute(): ...
def by_path(): ...
def by_own_name(): ...
def by_constant(): ...
def by_parameter(): ...
"""


def _given(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package: str, more: str = "") -> dict[str, bool]:
    """Each job of a made-up backend, without the package's name, with whether its function is known."""
    folder = tmp_path / "plugins" / package / "src" / package
    folder.mkdir(parents=True)
    (folder / "bodies.py").write_text(_BODIES.format(package=package), encoding="utf-8")
    root = _workspace(tmp_path, monkeypatch, package, _GIVEN.format(package=package) + more)
    return {job.name.removeprefix(package).lstrip(". "): job.reaches is not None for job in backend_jobs(root)}


def test_a_job_is_found_however_it_is_spelled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = ["cron", "settings", "attribute", "path", "own_name", "constant", "parameter"]
    assert _given(tmp_path, monkeypatch, "tai42_live_given") == {
        "listed": True,
        **{f"bodies.by_{name}": True for name in names},
    }


def test_a_job_the_source_does_not_say_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    more = """
def send(stored):
    queue.enqueue(stored["job"])
    queue.enqueue_many([stored])
    queue.enqueue("absent")
    queue.worker(functions=stored.jobs)

if False:
    hand_on(1, func=bodies.by_cron or None)
"""
    jobs = _given(tmp_path, monkeypatch, "tai42_live_unsaid", more)
    assert {name for name, is_known in jobs.items() if not is_known} == {
        "send stored['job']",
        "send queue.enqueue_many([stored])",
        "send 'absent'",
        "send stored.jobs",
        "bodies.by_cron or None",
    }


def test_a_backend_whose_jobs_are_not_found_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = "register_task_branches = lambda: None\nregister_task_branches()\n"
    root = _workspace(tmp_path, monkeypatch, "tai42_live_jobless", source)
    with pytest.raises(ValueError, match="tai42_live_jobless: no job found"):
        backend_jobs(root)
