"""The advisory cache: refresh matching, on-demand freshness, and the poll.

The store and the registry client are faked at the module seams; the module-level
cache and poll-task globals are reset around each test. The poll's loop-ownership
contract — the post-swap establisher (re)starts it on the serving loop, cancelling any
previous task — is driven directly against the test's running loop.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest

from tai42_skeleton.marketplace import advisories
from tai42_skeleton.marketplace.advisories import AdvisoryState, current, refresh
from tai42_skeleton.marketplace.errors import (
    ListingNotFoundError,
    RegistryResponseError,
    RegistryUnreachableError,
)
from tai42_skeleton.marketplace.resolve import ADDRESS_SOURCE
from tai42_skeleton.marketplace.settings import marketplace_settings
from tai42_skeleton.marketplace.store import InstallRecord


def _record(ref: str, version: str) -> InstallRecord:
    return InstallRecord(
        ref=ref, version=version, source="pypi", repository_url=None, tag=None, spec={}, installed_at=datetime.now(UTC)
    )


class _FakeStore:
    def __init__(self, rows: list[InstallRecord]) -> None:
        self._rows = rows
        self.calls = 0

    async def list_installed(self) -> list[InstallRecord]:
        self.calls += 1
        return self._rows


class _FakeRegistry:
    def __init__(self, per_listing: dict[str, object]) -> None:
        self._per_listing = per_listing
        self.calls: list[str] = []

    async def advisories(self, *, listing: str | None = None, since: str | None = None):
        assert listing is not None
        self.calls.append(listing)
        result = self._per_listing[listing]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture(autouse=True)
def _reset_module():
    advisories._state = None
    advisories._poll_task = None
    yield
    advisories._state = None
    advisories._poll_task = None


def _wire(monkeypatch, store: _FakeStore, registry: _FakeRegistry | None = None) -> None:
    monkeypatch.setattr(advisories, "MarketplaceInstallStore", lambda: store)
    if registry is not None:
        monkeypatch.setattr(advisories, "RegistryClient", lambda: registry)


# -- refresh -----------------------------------------------------------------


async def test_refresh_no_installs_makes_no_registry_call(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore([])
    registry = _FakeRegistry({})
    _wire(monkeypatch, store, registry)
    state = await refresh()
    assert state.advisories == []
    assert registry.calls == []  # nothing to ask about


async def test_refresh_keeps_only_non_withdrawn_affecting_advisories(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore([_record("tai42/toolbox", "1.0.0")])
    rows = [
        {"affected_versions": "<2.0", "withdrawn_at": None, "severity": "high", "summary": "affects 1.0"},
        {"affected_versions": ">=2.0", "withdrawn_at": None, "severity": "high", "summary": "not 1.0"},
        {"affected_versions": "<2.0", "withdrawn_at": "2026-01-01", "severity": "high", "summary": "withdrawn"},
    ]
    registry = _FakeRegistry({"tai42/toolbox": rows})
    _wire(monkeypatch, store, registry)
    state = await refresh()
    assert [a["summary"] for a in state.advisories] == ["affects 1.0"]


async def test_refresh_matches_a_prerelease_installed_version(monkeypatch: pytest.MonkeyPatch) -> None:
    # An installed prerelease must match a range via contains(prereleases=True).
    store = _FakeStore([_record("tai42/beta", "0.2.0rc1")])
    rows = [{"affected_versions": "<0.3", "withdrawn_at": None, "severity": "critical", "summary": "pre affected"}]
    registry = _FakeRegistry({"tai42/beta": rows})
    _wire(monkeypatch, store, registry)
    state = await refresh()
    assert [a["summary"] for a in state.advisories] == ["pre affected"]


async def test_refresh_skips_a_vanished_listing_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = _FakeStore([_record("tai42/gone", "1.0.0"), _record("tai42/live", "1.0.0")])
    live_rows = [{"affected_versions": "<2.0", "withdrawn_at": None, "severity": "low", "summary": "live adv"}]
    registry = _FakeRegistry(
        {"tai42/gone": ListingNotFoundError("marketplace listing not found: tai42/gone"), "tai42/live": live_rows}
    )
    _wire(monkeypatch, store, registry)
    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.marketplace.advisories"):
        state = await refresh()
    # The vanished ref is skipped (WARNING names it); the other ref's advisory lands.
    assert [a["summary"] for a in state.advisories] == ["live adv"]
    assert any("tai42/gone" in r.getMessage() for r in caplog.records)


async def test_refresh_asks_no_registry_about_an_address_install(monkeypatch: pytest.MonkeyPatch) -> None:
    # An install from an address has no registry listing to hold advisories.
    address_row = InstallRecord(ref="srv", version="0", source=ADDRESS_SOURCE, spec={}, installed_at=datetime.now(UTC))
    live_rows = [{"affected_versions": "<2.0", "withdrawn_at": None, "severity": "low", "summary": "live adv"}]
    registry = _FakeRegistry({"tai42/live": live_rows})
    _wire(monkeypatch, _FakeStore([address_row, _record("tai42/live", "1.0.0")]), registry)
    state = await refresh()
    assert registry.calls == ["tai42/live"]
    assert [a["summary"] for a in state.advisories] == ["live adv"]


async def test_refresh_transport_failure_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore([_record("tai42/toolbox", "1.0.0")])
    registry = _FakeRegistry({"tai42/toolbox": RegistryUnreachableError("down")})
    _wire(monkeypatch, store, registry)
    with pytest.raises(RegistryUnreachableError):
        await refresh()


async def test_refresh_skips_a_single_malformed_advisory_row_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # One advisory row with a non-PEP440 affected_versions must not abort the whole
    # refresh — it is skipped with a warning; the well-formed rows still land.
    store = _FakeStore([_record("tai42/toolbox", "1.0.0")])
    rows = [
        {"affected_versions": "not a specifier", "withdrawn_at": None, "severity": "high", "summary": "malformed"},
        {"affected_versions": "<2.0", "withdrawn_at": None, "severity": "high", "summary": "good"},
    ]
    registry = _FakeRegistry({"tai42/toolbox": rows})
    _wire(monkeypatch, store, registry)
    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.marketplace.advisories"):
        state = await refresh()
    assert [a["summary"] for a in state.advisories] == ["good"]
    assert any("malformed affected_versions" in r.getMessage() for r in caplog.records)


# -- _affects ----------------------------------------------------------------


def test_affects_list_typed_affected_versions_raises_response_error() -> None:
    # A JSON array affected_versions constructs a SpecifierSet without raising and
    # only fails INSIDE .contains() with an AttributeError — it must surface as a
    # typed RegistryResponseError (garbled registry data), never an untyped 500.
    with pytest.raises(RegistryResponseError, match="invalid affected_versions"):
        advisories._affects(["==1.0"], "1.0.0")


def test_affects_dict_typed_affected_versions_raises_response_error() -> None:
    # A JSON object affected_versions likewise builds a SpecifierSet then fails in
    # .contains() with an AttributeError — a typed RegistryResponseError, not a 500.
    with pytest.raises(RegistryResponseError, match="invalid affected_versions"):
        advisories._affects({"x": 1}, "1.0.0")


# -- current -----------------------------------------------------------------


async def test_current_serves_young_cache_without_a_registry_call(monkeypatch: pytest.MonkeyPatch) -> None:
    advisories._state = AdvisoryState(advisories=[{"summary": "cached"}], fetched_at=datetime.now(UTC))
    store = _FakeStore([])  # would be hit if refresh ran
    _wire(monkeypatch, store)
    state = await current(3600)
    assert state.advisories == [{"summary": "cached"}]
    assert store.calls == 0  # served from cache, no refresh


async def test_current_refreshes_a_stale_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    advisories._state = AdvisoryState(
        advisories=[{"summary": "old"}], fetched_at=datetime.now(UTC) - timedelta(seconds=10_000)
    )
    store = _FakeStore([])
    registry = _FakeRegistry({})
    _wire(monkeypatch, store, registry)
    state = await current(3600)
    assert state.advisories == []  # refreshed (no installs -> empty)
    assert store.calls == 1


# -- start_poll --------------------------------------------------------------


async def test_start_poll_disabled_starts_nothing_and_logs_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MARKETPLACE_ADVISORIES_POLL", "false")
    marketplace_settings.cache_clear()
    try:
        with caplog.at_level(logging.INFO, logger="tai42_skeleton.marketplace.advisories"):
            advisories.start_poll()
        assert advisories._poll_task is None
        assert caplog.records == []
    finally:
        marketplace_settings.cache_clear()


async def test_start_poll_enabled_logs_url_and_interval_and_spawns_on_running_loop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MARKETPLACE_ADVISORIES_POLL", "true")
    monkeypatch.setenv("MARKETPLACE_URL", "https://reg.example")
    monkeypatch.setenv("MARKETPLACE_ADVISORIES_INTERVAL_S", "1800")
    marketplace_settings.cache_clear()
    try:
        with caplog.at_level(logging.INFO, logger="tai42_skeleton.marketplace.advisories"):
            advisories.start_poll()
        assert advisories._poll_task is not None
        # The task attaches to the loop start_poll ran on (the real serving loop in
        # production, where the post-swap establisher drives it).
        assert advisories._poll_task.get_loop() is asyncio.get_running_loop()
        line = " ".join(r.getMessage() for r in caplog.records)
        assert "https://reg.example" in line
        assert "1800" in line
    finally:
        await advisories.stop_poll()
        marketplace_settings.cache_clear()


# -- restart semantics (post-swap re-establishment) --------------------------


async def test_start_poll_cancels_the_previous_task_and_spawns_a_fresh_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A second start_poll (a later epoch's post-swap establisher) cancels the previous
    # task and spawns a fresh one on the same running loop — never leaves two polls.
    monkeypatch.setenv("MARKETPLACE_ADVISORIES_POLL", "true")
    marketplace_settings.cache_clear()
    try:
        advisories.start_poll()
        first = advisories._poll_task
        assert first is not None

        advisories.start_poll()
        second = advisories._poll_task
        assert second is not None
        assert second is not first
        assert second.get_loop() is asyncio.get_running_loop()
        # Let the cancellation of the superseded task settle.
        await asyncio.sleep(0)
        assert first.cancelled() or first.done()
    finally:
        await advisories.stop_poll()
        marketplace_settings.cache_clear()


async def test_cancel_poll_cancels_and_forgets_the_running_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKETPLACE_ADVISORIES_POLL", "true")
    marketplace_settings.cache_clear()
    try:
        advisories.start_poll()
        task = advisories._poll_task
        assert task is not None
        advisories.cancel_poll()
        assert advisories._poll_task is None
        await asyncio.sleep(0)
        assert task.cancelled()
        advisories.cancel_poll()  # nothing running: a no-op
    finally:
        await advisories.stop_poll()
        marketplace_settings.cache_clear()


async def test_a_stopped_poll_leaves_no_retired_settings_for_the_sweep_to_report(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The retire stops the poll and then sweeps the retired settings generation: the
    # stopped loop's settings must not be reported as still held.
    from tai42_kit.clients.base import advance_client_epoch
    from tai42_kit.settings import reset_all_settings, sweep_stale_settings

    monkeypatch.setenv("MARKETPLACE_ADVISORIES_POLL", "true")
    marketplace_settings.cache_clear()
    try:
        advisories.start_poll()
        await asyncio.sleep(0)  # the loop runs up to its first sleep, holding its settings
        await advisories.stop_poll()
        retired = advance_client_epoch()
        reset_all_settings()
        with caplog.at_level(logging.ERROR, logger="tai42_kit.settings.cache_registry"):
            held = [h for h in sweep_stale_settings(retired) if h.settings_type.endswith(".MarketplaceSettings")]
    finally:
        await advisories.stop_poll()
        marketplace_settings.cache_clear()

    assert held == []
    assert "MarketplaceSettings" not in caplog.text


async def test_start_poll_twice_leaves_exactly_one_task_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKETPLACE_ADVISORIES_POLL", "true")
    marketplace_settings.cache_clear()
    try:
        advisories.start_poll()
        first = advisories._poll_task
        advisories.start_poll()
        await asyncio.sleep(0)
        live = [t for t in asyncio.all_tasks() if t.get_name() == "tai-marketplace-advisories" and not t.done()]
        assert live == [advisories._poll_task]
        assert first is not None
        assert first.cancelled()
    finally:
        await advisories.stop_poll()
        marketplace_settings.cache_clear()


# -- start_advisories_poll: the post-swap establisher ------------------------


def _serving(monkeypatch: pytest.MonkeyPatch, *, served: bool, store: bool) -> list[bool]:
    from tai42_skeleton.app.route_registry import route_registry

    monkeypatch.setattr(route_registry, "serves_operation", lambda name: served and name == "marketplace_advisories")
    monkeypatch.setattr(advisories, "component_store_configured", lambda component: store)
    started: list[bool] = []
    monkeypatch.setattr(advisories, "start_poll", lambda: started.append(True))
    return started


def test_the_establisher_starts_the_poll_where_the_operation_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _serving(monkeypatch, served=True, store=True)
    advisories.start_advisories_poll()
    assert started == [True]


async def test_the_establisher_starts_nothing_where_the_operation_is_not_served(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A poll an earlier generation started is cancelled: a reload that stops serving the
    # operation leaves no poll alive.
    earlier = asyncio.create_task(asyncio.sleep(3600))
    advisories._poll_task = earlier
    started = _serving(monkeypatch, served=False, store=True)
    with caplog.at_level(logging.INFO, logger="tai42_skeleton.marketplace.advisories"):
        advisories.start_advisories_poll()
    assert started == []
    assert advisories._poll_task is None
    await asyncio.sleep(0)
    assert earlier.cancelled()
    assert any(
        "advisory poll not started — the marketplace_advisories operation is not served" in r.getMessage()
        for r in caplog.records
    )


async def test_the_establisher_skips_and_cancels_when_the_store_is_unconfigured(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Store-less: one INFO skip line and nothing started, killing the forever-hourly warning
    # loop against an absent inventory; an earlier generation's poll is cancelled.
    earlier = asyncio.create_task(asyncio.sleep(3600))
    advisories._poll_task = earlier
    started = _serving(monkeypatch, served=True, store=False)
    with caplog.at_level(logging.INFO, logger="tai42_skeleton.marketplace.advisories"):
        advisories.start_advisories_poll()
    assert started == []
    assert advisories._poll_task is None
    await asyncio.sleep(0)
    assert earlier.cancelled()
    assert any("advisory poll skipped" in r.getMessage() for r in caplog.records)


# -- _poll_loop + stop_poll --------------------------------------------------


async def test_poll_loop_survives_one_failing_refresh(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = {"n": 0}
    slept: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        # One-shot: allow one refresh, then stop the loop.
        slept.append(seconds)
        calls["n"] += 1
        if calls["n"] >= 2:
            raise asyncio.CancelledError

    async def _boom() -> AdvisoryState:
        raise RegistryUnreachableError("poll down")

    monkeypatch.setattr(advisories.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(advisories, "refresh", _boom)
    with (
        caplog.at_level(logging.WARNING, logger="tai42_skeleton.marketplace.advisories"),
        pytest.raises(asyncio.CancelledError),
    ):
        await advisories._poll_loop(30.0, "https://registry.example")
    # The failing poll logged a WARNING naming the registry, and the loop continued to
    # the next sleep of the same interval.
    assert any("poll failed for https://registry.example" in r.getMessage() for r in caplog.records)
    assert slept == [30.0, 30.0]


async def test_poll_loop_warns_on_high_or_critical_advisory(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A fresh snapshot carrying a high/critical advisory logs each at WARNING naming
    # the listing, severity, and summary; lower severities stay silent.
    calls = {"n": 0}

    async def _fake_sleep(_seconds: float) -> None:
        calls["n"] += 1
        if calls["n"] >= 2:  # one refresh, then stop the loop
            raise asyncio.CancelledError

    async def _fresh() -> AdvisoryState:
        return AdvisoryState(
            advisories=[
                {"listing": "tai42/toolbox", "severity": "critical", "summary": "RCE"},
                {"listing": "tai42/other", "severity": "low", "summary": "cosmetic"},
            ],
            fetched_at=datetime.now(UTC),
        )

    monkeypatch.setattr(advisories.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(advisories, "refresh", _fresh)
    with (
        caplog.at_level(logging.WARNING, logger="tai42_skeleton.marketplace.advisories"),
        pytest.raises(asyncio.CancelledError),
    ):
        await advisories._poll_loop(30.0, "https://registry.example")
    warnings = [r.getMessage() for r in caplog.records]
    assert any("tai42/toolbox" in m and "critical" in m and "RCE" in m for m in warnings)
    # The low-severity advisory is not warned about.
    assert not any("cosmetic" in m for m in warnings)


async def test_stop_poll_cancels_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKETPLACE_ADVISORIES_POLL", "true")
    marketplace_settings.cache_clear()
    try:
        advisories.start_poll()
        task = advisories._poll_task
        assert task is not None
        await advisories.stop_poll()
        assert task.cancelled()
        assert advisories._poll_task is None
    finally:
        marketplace_settings.cache_clear()
