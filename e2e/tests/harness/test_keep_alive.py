"""Every server the harness starts for the tests keeps an idle connection longer than any test lives, or as long as
its stack says. No stack boots."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tai42_e2e import marketplace, spawning
from tai42_e2e._threaded import ThreadedServer
from tai42_e2e.marketplace import MarketplaceService
from tai42_e2e.spawning import KEEP_ALIVE_SECONDS, spawn_embed_host, spawn_serve_fleet
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import Topology

pytestmark = pytest.mark.needs("no-stack")


def _serve(stack: TaiStack, root: Path) -> None:
    spawn_serve_fleet(stack, "tai", root / "manifest.yml", ["a", "b"])


def _embed(stack: TaiStack, root: Path) -> None:
    spawn_embed_host(stack, "a")


@pytest.mark.parametrize(("own", "window"), [(None, KEEP_ALIVE_SECONDS), (5, 5)])
@pytest.mark.parametrize(("start", "servers"), [(_serve, 2), (_embed, 1)])
def test_every_server_of_a_stack_is_given_the_window(
    start: Callable[[TaiStack, Path], None],
    servers: int,
    own: int | None,
    window: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    argvs: list[list[str]] = []
    monkeypatch.setattr(spawning, "spawn", lambda stack, spec: argvs.append(spec.argv))
    monkeypatch.setattr(spawning, "child_env", lambda *_: {})
    monkeypatch.setattr(spawning, "uvicorn_bin", lambda: "uvicorn")
    stack = SimpleNamespace(
        app_ports=[1, 2],
        host="127.0.0.1",
        config=SimpleNamespace(
            topology=Topology.REPLICAS,
            workers=1,
            transport="http",
            cwd_overrides={},
            embed_app="host:app",
            keep_alive_seconds=own,
        ),
        infra=SimpleNamespace(settings=SimpleNamespace(worker_healthcheck_timeout=60)),
        config_dir=tmp_path,
        logs_dir=tmp_path,
    )
    start(cast(TaiStack, stack), tmp_path)
    assert len(argvs) == servers
    for argv in argvs:
        assert argv[argv.index("--timeout-keep-alive") + 1] == str(window)


def test_the_registry_is_given_the_window_after_its_separator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(marketplace._MARKETPLACE_OWNER_ENV, "acme")
    infra = cast(Any, SimpleNamespace(pg=SimpleNamespace(create_empty_db=lambda name: None)))
    service = MarketplaceService(infra, tmp_path, index_url="http://127.0.0.1:1")
    monkeypatch.setattr(service, "_bin", lambda: "tai42-marketplace")
    for step in ("_apply_ddl", "_spawn_all", "_wait_ready"):
        monkeypatch.setattr(service, step, lambda: None)
    service.boot()
    assert service._specs["mp-api"].argv[-3:] == ["--", "--timeout-keep-alive", str(KEEP_ALIVE_SECONDS)]


def test_a_threaded_server_is_given_the_window() -> None:
    server = ThreadedServer(None, "127.0.0.1", 1)
    assert server._server.config.timeout_keep_alive == KEEP_ALIVE_SECONDS
