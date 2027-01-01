"""The stand-in app, bound while a made-up package registers with it at import."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app

from _whole_repo_checks.offline_app import import_shipped_modules, in_new_process, is_stand_in, offline_app
from _whole_repo_checks.shipped import ShippedPackage

_MODULE = """
from tai42_contract.app import tai42_app

BASE = tai42_app.http.mount_base()

@tai42_app.tools.tool(name="sample")
def tool():
    return "tool"

@tai42_app.lifecycle.on_startup
def start():
    return "started"

@tai42_app.http.custom_route("/sample", ["GET", "POST"], summary="A sample")
def route():
    return "route"
"""


def test_modules_import_register_and_leave_the_app_as_it_was(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "offline_app_sample"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "doors.py").write_text(_MODULE, encoding="utf-8")
    (package / "__main__.py").write_text("raise SystemExit('the program ran')", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    names = ["offline_app_sample", "offline_app_sample.__main__", "offline_app_sample.doors"]
    before = SimpleNamespace(http=object())
    with tai42_app.bound(before):
        with offline_app() as app:
            import_shipped_modules([ShippedPackage("offline_app_sample", Path(), dict.fromkeys(names, Path()))])
        assert tai42_app.http is before.http
    doors = sys.modules["offline_app_sample.doors"]
    assert (doors.start(), doors.route()) == ("started", "route")
    assert (is_stand_in(doors.BASE), is_stand_in(doors.start)) == (True, False)
    [route] = app.http.routes
    assert (route.path, route.methods, route.handler) == ("/sample", ("GET", "POST"), doors.route)


def test_a_new_process_gives_the_result_and_raises_the_error() -> None:
    assert in_new_process(os.getpid) != os.getpid()
    with pytest.raises(ZeroDivisionError):
        in_new_process(divmod, 1, 0)
