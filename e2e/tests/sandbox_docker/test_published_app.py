"""A published app on the real docker provider, each case an app of its own:

- its first request starts it, and none before does; that request and the ones after it are timed, each figure a
  property of the case in the run's report;
- it sleeps once idle, and the next request wakes and starts it, the file it wrote outside its version's folder kept;
- its test version runs beside the live one, both on one port number, each answered by its own process on its own
  data.

Docker-gated: collected only with ``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from tai42_e2e.publications import app_lane
from tai42_e2e.stack import TaiStack
from tai42_e2e.timing import timed
from tai42_e2e.topology import Infra

from ._code_tool_support import medians_in_turns, record_figures
from ._published_app_support import STARTED, booted_docker_publishing_stack, new_app, page_at, starts_at

pytestmark = [
    pytest.mark.needs(
        "kind:publishing",
        "kind:identity",
        "kind:storage",
        "setting:agent-kind:e2e-fake-kind",
        "helper:docker-engine",
    ),
    pytest.mark.timeout(300),
]

#: How many requests to an app that is up the figure of one is the median of.
_TIMED_REQUESTS = 10


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from booted_docker_publishing_stack(infra, tmp_path_factory.mktemp("publishing-docker"))


async def test_the_first_request_starts_the_app_and_the_next_ones_find_it_up(
    stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    async with new_app(stack, uniq) as app:
        version = await app.publish("live")
        address = version["address"]
        unasked = await app_lane(app.api, app.name)
        assert (unasked["state"], unasked["started_at"]) == ("asleep", None)

        page, first_ms = await timed(page_at(stack, address))
        assert page == "live"
        up = await app_lane(app.api, app.name)
        assert (up["state"], up["held_version"]) == ("up", version["version"])

        warm = await medians_in_turns({"warm_app_request": lambda: page_at(stack, address)}, _TIMED_REQUESTS)
        assert await starts_at(stack, address) == STARTED
        record_figures(record_property, {"first_app_request": round(first_ms, 1), **warm})


async def test_an_idle_app_sleeps_and_wakes_at_the_next_request_with_its_data(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with new_app(stack, uniq) as app:
        address = (await app.publish("live"))["address"]
        assert await starts_at(stack, address) == STARTED

        await app.slept()

        assert await starts_at(stack, address) == STARTED * 2
        assert await page_at(stack, address) == "live"
        assert (await app_lane(app.api, app.name))["state"] == "up"


async def test_the_test_version_runs_beside_the_live_one_on_the_same_port(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with new_app(stack, uniq) as app:
        address = (await app.publish("live"))["address"]
        assert await page_at(stack, address) == "live"

        preview = (await app.publish("test", live=False))["preview_address"]

        assert await page_at(stack, preview) == "test"
        assert await page_at(stack, address) == "live"
        for lane in ("live", "test"):
            assert (await app_lane(app.api, app.name, lane))["state"] == "up"
        assert await starts_at(stack, preview) == STARTED
        assert await starts_at(stack, address) == STARTED
