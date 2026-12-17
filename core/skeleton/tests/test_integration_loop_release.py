"""An ``integration`` test's pooled clients are closed at its teardown; another test's are left to it.

The suite's release fixtures run in a pytest session of their own, over pooled clients that log each
close, so the proof needs no live backend.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from . import _integration_loop_release

_INI = """\
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = function
markers =
    integration: a real-backend test
"""

_TESTS = """\
from pathlib import Path

import pytest
from tai42_kit.clients.base import PooledClient

CLOSED = Path(__file__).with_name("closed.log")


class LoggedClient(PooledClient):
    async def _create(self, **kwargs: object) -> object:
        return kwargs["url"]

    async def _close(self, client: object) -> None:
        with CLOSED.open("a") as log:
            log.write(f"{client}\\n")


async def lease(url: str) -> None:
    async with LoggedClient().current(url=url):
        pass


@pytest.fixture
async def cleanup_lease():
    yield
    await lease("integration-fixture-teardown")


@pytest.mark.integration
async def test_an_integration_test_leases() -> None:
    await lease("integration-test")


@pytest.mark.integration
async def test_an_integration_fixture_leases_at_its_teardown(cleanup_lease: None) -> None:
    pass


@pytest.mark.integration
def test_a_sync_integration_test() -> None:
    pass


async def test_an_unmarked_test_leases() -> None:
    await lease("unmarked-test")
"""


def test_an_integration_test_s_pooled_clients_are_closed_after_its_fixtures_teardown(tmp_path: Path) -> None:
    (tmp_path / "pytest.ini").write_text(_INI)
    (tmp_path / "conftest.py").write_text(Path(_integration_loop_release.__file__).read_text())
    (tmp_path / "test_leases.py").write_text(_TESTS)

    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", str(tmp_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    assert "4 passed" in run.stdout
    closed = (tmp_path / "closed.log").read_text().splitlines()
    assert sorted(closed) == ["integration-fixture-teardown", "integration-test"]
