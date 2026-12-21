"""The loop release for tests: a test that takes it has its loop's pooled clients closed at its teardown.

The fixture runs in a pytest session of its own, over a pooled client that logs each close, so a
test's teardown is seen from outside it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_INI = """\
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = function
"""

_CONFTEST = """\
from tai42_kit.loop_bound_testing import loop_resources_released

__all__ = ["loop_resources_released"]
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


@pytest.mark.usefixtures("loop_resources_released")
async def test_a_test_that_takes_the_release_leases() -> None:
    await lease("released")


async def test_a_test_without_it_leases() -> None:
    await lease("kept")
"""


def test_a_test_that_takes_the_release_has_its_loop_s_pooled_clients_closed(tmp_path: Path) -> None:
    (tmp_path / "pytest.ini").write_text(_INI)
    (tmp_path / "conftest.py").write_text(_CONFTEST)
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
    assert "2 passed" in run.stdout
    assert (tmp_path / "closed.log").read_text().splitlines() == ["released"]
