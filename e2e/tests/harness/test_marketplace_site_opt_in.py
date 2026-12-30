"""The public marketplace site's opt-in, ``TAI_E2E_MARKETPLACE_SITE``.

Pure unit tests (no infra, no registry, no site build): the setting, and what the studio
runner starts, reaps and tears down with the site on and off.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from tai42_e2e import studio_runner
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.studio_runner import StudioRunnerSettings, _MarketplaceBundle, _pinned_ports, _start_marketplace

pytestmark = pytest.mark.needs("no-stack")


class _Surface:
    """One started surface: logs its calls, and raises from the ones named in ``failing``."""

    base_url = "http://127.0.0.1:1"
    url = "http://127.0.0.1:2"

    def __init__(self, name: str, log: list[str], failing: frozenset[str] = frozenset()) -> None:
        self._name = name
        self._log = log
        self._failing = failing

    def _call(self, act: str) -> None:
        self._log.append(f"{self._name}.{act}")
        if act in self._failing:
            raise RuntimeError(f"{self._name} {act} failed")

    def boot(self) -> None:
        self._call("boot")

    def build(self) -> None:
        self._call("build")

    def start(self) -> None:
        self._call("start")

    def stop(self) -> None:
        self._call("stop")

    def teardown(self) -> None:
        self._call("teardown")


def _bundle(log: list[str], *, website: _Surface | None, registry: _Surface | None = None) -> _MarketplaceBundle:
    return _MarketplaceBundle(
        index=cast(Any, _Surface("index", log)),
        service=cast(Any, registry or _Surface("registry", log)),
        website=cast(Any, website),
    )


def _wire_surfaces(monkeypatch: pytest.MonkeyPatch, log: list[str], site: _Surface) -> None:
    """Stand the surfaces ``_start_marketplace`` starts in with recorded ones."""

    async def seed(*_: object, **__: object) -> None:
        log.append("seed")

    def resolve_web_repo() -> Path:
        log.append("site.checkout")
        return Path("web")

    monkeypatch.setattr(studio_runner, "forge_fixture_artifacts", lambda _: {})
    monkeypatch.setattr(studio_runner, "FixturePackageIndex", lambda: _Surface("index", log))
    monkeypatch.setattr(studio_runner, "MarketplaceService", lambda *_, **__: _Surface("registry", log))
    monkeypatch.setattr(studio_runner, "seed_fixture_catalog", seed)
    monkeypatch.setattr(studio_runner, "seed_epsilon_listing", seed)
    monkeypatch.setattr(studio_runner, "seed_iota_listing", seed)
    monkeypatch.setattr(studio_runner, "seed_kappa_listing", seed)
    monkeypatch.setattr(studio_runner, "_resolve_web_repo", resolve_web_repo)
    monkeypatch.setattr(studio_runner, "_MarketplaceWebSite", lambda *_, **__: site)


# ---- the setting --------------------------------------------------------


def test_the_site_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_E2E_MARKETPLACE", "1")
    monkeypatch.delenv("TAI_E2E_MARKETPLACE_SITE", raising=False)
    assert HarnessSettings().marketplace_site is False


def test_the_site_is_on_by_its_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_E2E_MARKETPLACE", "1")
    monkeypatch.setenv("TAI_E2E_MARKETPLACE_SITE", "1")
    assert HarnessSettings().marketplace_site is True


def test_the_site_without_the_registry_raises_naming_both(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_E2E_MARKETPLACE", "0")
    monkeypatch.setenv("TAI_E2E_MARKETPLACE_SITE", "1")
    with pytest.raises(ValidationError, match="TAI_E2E_MARKETPLACE_SITE is on while TAI_E2E_MARKETPLACE is off"):
        HarnessSettings()


# ---- the runner ---------------------------------------------------------


def test_the_site_port_is_claimed_only_with_the_site_on() -> None:
    runner = StudioRunnerSettings()
    registry_only = _pinned_ports(HarnessSettings(marketplace=True, marketplace_site=False), runner)
    with_site = _pinned_ports(HarnessSettings(marketplace=True, marketplace_site=True), runner)
    assert runner.ui_mp_port in registry_only
    assert runner.ui_mp_web_port not in registry_only
    assert with_site == [*registry_only, runner.ui_mp_web_port]


def test_site_off_starts_the_registry_alone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log: list[str] = []
    _wire_surfaces(monkeypatch, log, _Surface("site", log))
    bundle = _start_marketplace(
        cast(Any, None), tmp_path, StudioRunnerSettings(), idp_base_url="http://127.0.0.1:3", with_site=False
    )
    assert bundle.website is None
    assert log == ["index.start", "registry.boot", *["seed"] * 4]


def test_site_on_builds_and_serves_it_over_the_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log: list[str] = []
    site = _Surface("site", log)
    _wire_surfaces(monkeypatch, log, site)
    bundle = _start_marketplace(
        cast(Any, None), tmp_path, StudioRunnerSettings(), idp_base_url="http://127.0.0.1:3", with_site=True
    )
    assert bundle.website is cast(Any, site)
    assert log == ["index.start", "registry.boot", *["seed"] * 4, "site.checkout", "site.build", "site.start"]


def test_a_failed_site_build_reaps_every_surface_and_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log: list[str] = []
    _wire_surfaces(monkeypatch, log, _Surface("site", log, frozenset({"build", "teardown"})))
    with pytest.raises(RuntimeError, match="site build failed"):
        _start_marketplace(
            cast(Any, None), tmp_path, StudioRunnerSettings(), idp_base_url="http://127.0.0.1:3", with_site=True
        )
    assert log[-3:] == ["site.teardown", "registry.teardown", "index.stop"]


def test_teardown_without_a_site_reaps_the_registry_and_the_index() -> None:
    log: list[str] = []
    _bundle(log, website=None).teardown()
    assert log == ["registry.teardown", "index.stop"]


def test_teardown_reaps_every_surface_and_reports_each_failure() -> None:
    log: list[str] = []
    failing = frozenset({"teardown"})
    bundle = _bundle(log, website=_Surface("site", log, failing), registry=_Surface("registry", log, failing))
    with pytest.raises(RuntimeError) as exc:
        bundle.teardown()
    assert "web site: RuntimeError('site teardown failed')" in str(exc.value)
    assert "registry: RuntimeError('registry teardown failed')" in str(exc.value)
    assert log == ["site.teardown", "registry.teardown", "index.stop"]
