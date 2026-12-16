"""Fixtures for the opt-in marketplace test area.

Scoped to the gated directory so nothing marketplace-flavored is imported at
collection when ``TAI_E2E_MARKETPLACE`` is unset (``tests/conftest.py`` adds
``marketplace/*`` to ``collect_ignore_glob``, so this file never loads).

The area boots one registry + one skeleton stack per module: the forged fixture
artifacts are session-shared (forging is pure and expensive), but the package
index, registry, and stack reset per module so the staged ``0.1.0``→``0.2.0``
publish dance starts against a clean, empty catalog every time.

Every marketplace stack builds its plugin environments under its own plugins
directory (``TAI_PLUGINS_DIR``), never in the image — the harness interpreter's own
environment, the one every stack serves from. :func:`_image_state_guard` proves it:
it asserts the fixture distributions are absent from that environment before the
area runs AND after it finishes, raising loudly (never auto-cleaning) on a find.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.metadata
import secrets
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tai42_e2e import Infra
from tai42_e2e.booting import boot_stack
from tai42_e2e.catalog_seed import (
    assert_zeta_ranges_bracket_running_contract,
    forge_zeta_wheel,
    seed_fixture_catalog,
    seed_lambda_listing,
    seed_mu_nu_listings,
    seed_zeta_listing,
)
from tai42_e2e.fixture_catalog import (
    ALPHA_PACKAGE,
    BETA_PACKAGE,
    DELTA_PACKAGE,
    EPSILON_PACKAGE,
    ETA_PACKAGE,
    ETALIB_PACKAGE,
    GAMMA_PACKAGE,
    LAMBDA_PACKAGE,
    MU_PACKAGE,
    NU_PACKAGE,
    OMICRON_PACKAGE,
    RHO_PACKAGE,
    SHAREDLIB_PACKAGE,
    SIGMA_PACKAGE,
    THETA_PACKAGE,
    ZETA_COMPAT_VERSION,
    ZETA_INCOMPAT_VERSION,
    ZETA_NARROW_CONTRACT_RANGE,
    ZETA_PACKAGE,
    ZETA_WIDE_CONTRACT_RANGE,
    FixtureArtifacts,
    forge_fixture_artifacts,
)
from tai42_e2e.manifests import (
    build_marketplace_authz_stack,
    build_marketplace_connectors_stack,
    build_marketplace_no_store_stack,
    build_marketplace_skills_stack,
    build_marketplace_stack,
    build_marketplace_supervised_stack,
    build_router_merge_stack,
)
from tai42_e2e.marketplace import MarketplaceService
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.pkgsource import BuiltWheel, FixturePackageIndex
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.started_servers import started

from ._market_support import MarketInstaller

_MARKETPLACE_DIR = Path(__file__).parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Step the ENTIRE marketplace suite aside under a real ``marketplace-pypi`` seam.

    The module-scoped ``marketplace_service`` fixture unconditionally seeds the forged fixture
    catalog (alpha/beta/gamma) through the real seed+ingest pipeline. Under
    ``TAI_E2E_REAL=marketplace-pypi`` ``_service_env`` drops ``MP_PYPI_BASE_URL``, so the
    registry resolves wheels from live pypi.org — where the forged packages do not exist — and
    the shared fixture ERRORS at setup, false-failing every marketplace module (not just the
    webhook-ingest one). So the whole suite steps aside while marketplace-pypi is real. Inert when
    marketplace-pypi is not real: the suite still runs normally behind ``TAI_E2E_MARKETPLACE=1``
    (and this conftest never loads at all when that opt-in is unset). ``marketplace-github``
    keeps its fixture pypi override, so only its github-ingest leg steps aside — that stays
    gated in ``test_webhook_ingest.py``."""
    if not HarnessSettings().is_real("marketplace-pypi"):
        return
    skip = pytest.mark.skip(
        reason="forged fixtures can't resolve from real pypi; real marketplace-pypi leg under TAI_E2E_REAL"
    )
    for item in items:
        try:
            item.path.relative_to(_MARKETPLACE_DIR)
        except ValueError:
            continue
        item.add_marker(skip)


# The fixture distributions a marketplace install builds into a plugin environment.
# The image guard asserts none of them ever reaches the image.
_FIXTURE_DISTRIBUTIONS = (
    ALPHA_PACKAGE,
    BETA_PACKAGE,
    GAMMA_PACKAGE,
    DELTA_PACKAGE,
    EPSILON_PACKAGE,
    THETA_PACKAGE,
    ZETA_PACKAGE,
    ETA_PACKAGE,
    ETALIB_PACKAGE,
    LAMBDA_PACKAGE,
    MU_PACKAGE,
    NU_PACKAGE,
    OMICRON_PACKAGE,
    SHAREDLIB_PACKAGE,
    RHO_PACKAGE,
    SIGMA_PACKAGE,
)


def _assert_fixture_distributions_absent() -> None:
    """Raise if any fixture distribution resolves in the image. Distribution
    lookup re-scans sys.path per call and the harness process never puts a plugin
    layer on its own path, so the check is accurate."""
    for name in _FIXTURE_DISTRIBUTIONS:
        try:
            importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        raise RuntimeError(
            f"fixture distribution {name} is installed in the image environment, which no marketplace "
            f"install may reach; remove it with: uv pip uninstall {name}"
        )


@pytest.fixture(scope="session", autouse=True)
def _image_state_guard() -> Iterator[None]:
    """Assert the fixture distributions are ABSENT from the image before the first
    marketplace test and after the last — an install builds only plugin
    environments, so a find here is a real leak into the image, raised loudly,
    never auto-cleaned."""
    _assert_fixture_distributions_absent()
    yield
    _assert_fixture_distributions_absent()


@pytest.fixture(scope="session", autouse=True)
def _pip_preflight() -> None:
    """Assert ``{python} -m pip --version`` exits 0 up front.

    A uv-synced venv ships no pip of its own; it is present here only because
    tai42-skeleton declares ``pip>=25`` as a runtime dependency, which the editable
    sibling carries into the harness venv. A failure means that runtime dep was
    dropped — a regression in the installer's own contract, named loudly rather
    than papered over by adding pip to this repo's deps."""
    proc = subprocess.run([sys.executable, "-m", "pip", "--version"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            "the venv has no importable 'pip' module (`python -m pip --version` failed); the marketplace "
            "installer shells out to `sys.executable -m pip`, which relies on tai42-skeleton's `pip>=25` runtime "
            f"dependency. Restore that dependency rather than adding pip to tai42-e2e.\n{proc.stdout}\n{proc.stderr}"
        )


@pytest.fixture
def market_installer() -> Iterator[MarketInstaller]:
    """Per-test install ledger whose teardown uninstalls every install even on a mid-body
    failure — so an aborted spec never leaves an installed plugin on the module's stack to
    cascade into the next spec."""
    installer = MarketInstaller()
    try:
        yield installer
    finally:
        # A fresh loop: the test's own event loop is already closed at fixture teardown,
        # and each ApiClient call opens a short-lived, loop-unbound connection.
        asyncio.run(installer.acleanup())


@pytest.fixture(scope="session")
def fixture_artifacts(tmp_path_factory: pytest.TempPathFactory) -> FixtureArtifacts:
    """Forge every fixture artifact (:class:`FixtureArtifacts`: the pypi-sourced wheels and
    the two delta source tarballs) once per session — the artifacts are immutable and
    shared across modules."""
    return forge_fixture_artifacts(tmp_path_factory.mktemp("artifacts"))


@pytest.fixture(scope="session")
def zeta_compat_wheels(tmp_path_factory: pytest.TempPathFactory) -> tuple[BuiltWheel, BuiltWheel]:
    """Forge zeta's two compat wheels once per session: ``0.1.0`` declaring the
    wide contract range (contains the running contract) and ``0.2.0`` declaring
    the narrow future range (excludes it), each in lockstep with its built
    ``Requires-Dist``. Immutable and shared across modules like the other forged
    artifacts."""
    out = tmp_path_factory.mktemp("zeta-artifacts")
    return (
        forge_zeta_wheel(ZETA_COMPAT_VERSION, out, contract_range=ZETA_WIDE_CONTRACT_RANGE),
        forge_zeta_wheel(ZETA_INCOMPAT_VERSION, out, contract_range=ZETA_NARROW_CONTRACT_RANGE),
    )


@pytest.fixture(scope="module")
def zeta_catalog(
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
    zeta_compat_wheels: tuple[BuiltWheel, BuiltWheel],
) -> tuple[BuiltWheel, BuiltWheel]:
    """Publish the zeta compat listing (0.1.0 wide, 0.2.0 narrow) into this
    module's registry through the real admin-seed + ingest pipeline, and return
    the two wheels. Asserts the compat bracket against the installed
    tai42-contract first, so a spec never runs against a contract version the
    fixture ranges do not bracket. Requested only by the compat specs — the
    shared browse catalog stays alpha/beta/gamma."""
    assert_zeta_ranges_bracket_running_contract()
    asyncio.run(seed_zeta_listing(marketplace_service, package_index, zeta_compat_wheels))
    return zeta_compat_wheels


@pytest.fixture(scope="module")
def mu_nu_catalog(
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
    fixture_artifacts: FixtureArtifacts,
) -> None:
    """Publish mu and nu at ``0.1.0`` and ``0.2.0`` into this module's registry, with
    both sharedlib versions on its index (:func:`seed_mu_nu_listings`). Requested only
    by the plugin-layer resolution specs — the shared browse catalog stays
    alpha/beta/gamma."""
    asyncio.run(seed_mu_nu_listings(marketplace_service, package_index, fixture_artifacts))


@pytest.fixture(scope="module")
def package_index() -> Iterator[FixturePackageIndex]:
    """A fresh, empty package index per module. Registration is staged by
    ``seed_fixture_catalog`` (and the webhook-ingest spec) against this module's
    own registry, so a per-module index keeps the staged publish order clean."""
    yield from started(FixturePackageIndex())


@pytest.fixture(scope="module")
def marketplace_service(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    package_index: FixturePackageIndex,
    fixture_artifacts: FixtureArtifacts,
) -> Iterator[MarketplaceService]:
    """Boot the registry (the API server on an isolated PG DB) and seed the
    pypi-sourced fixture catalog through the real admin-seed + ingest pipeline.
    Module-scoped like every stack fixture, so a ``stop()``/``start()`` outage
    inside one module never leaks into another."""
    root = tmp_path_factory.mktemp("marketplace-registry")
    mp = MarketplaceService(infra, root, index_url=package_index.url)
    try:
        mp.boot()
        asyncio.run(seed_fixture_catalog(mp, package_index, fixture_artifacts))
    except BaseException:
        # Reclaim resources on a boot/seed failure, but suppress teardown's own
        # secondary error: teardown aggregates-and-raises on any leak, which would
        # otherwise replace the original boot/seed failure in this double-fault
        # window. The original error must propagate.
        with contextlib.suppress(Exception):
            mp.teardown()
        raise
    try:
        yield mp
    finally:
        mp.teardown()


@pytest.fixture(scope="module")
def marketplace_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
) -> Iterator[TaiStack]:
    """A skeleton stack wired at the harness-run registry: the marketplace router,
    a short advisories poll, the attribution store on the stack's own PG clone,
    and the fixture package index the installer resolves wheels from."""
    resource_kwargs = {
        "marketplace_url": marketplace_service.base_url,
        "package_index_url": package_index.url,
    }
    yield from boot_stack(
        infra,
        tmp_path_factory.mktemp("marketplace"),
        build_marketplace_stack,
        resource_kwargs=resource_kwargs,
    )


@pytest.fixture(scope="module")
def marketplace_supervised_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
    fixture_artifacts: FixtureArtifacts,
) -> Iterator[TaiStack]:
    """The supervised marketplace stack with a backend sibling, its registry also
    carrying the lambda listing (a plugin whose tool module defines a recycle-class settings
    group)."""
    asyncio.run(seed_lambda_listing(marketplace_service, package_index, fixture_artifacts))
    resource_kwargs = {
        "marketplace_url": marketplace_service.base_url,
        "package_index_url": package_index.url,
    }
    yield from boot_stack(
        infra,
        tmp_path_factory.mktemp("marketplace-supervised"),
        build_marketplace_supervised_stack,
        resource_kwargs=resource_kwargs,
    )


@pytest.fixture(scope="module")
def router_merge_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
) -> Iterator[TaiStack]:
    """The marketplace stack with the SPA catch-all router mounted LAST — the home
    of the plugin-router/middleware auto-merge spec. Wired at the harness-run
    registry + fixture index exactly like ``marketplace_stack`` so its install door
    resolves and installs the epsilon fixture wheel."""
    resource_kwargs = {
        "marketplace_url": marketplace_service.base_url,
        "package_index_url": package_index.url,
    }
    yield from boot_stack(
        infra,
        tmp_path_factory.mktemp("router-merge"),
        build_router_merge_stack,
        resource_kwargs=resource_kwargs,
    )


@pytest.fixture(scope="module")
def marketplace_connectors_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
    oauth_idp: OAuthIdp,
) -> Iterator[TaiStack]:
    """The marketplace stack with the connectors surface mounted — the home of the
    descriptor-only (``source='spec'``) connector install lifecycle (iota / kappa).

    Wired at the harness-run registry + fixture index like ``marketplace_stack`` so its
    install door resolves a descriptor listing, PLUS a live connector store (random
    per-stack crypto keys) so the installed provider is listed and a no-auth connect
    launches its managed stdio MCP server. The OAuth/MCP stub base
    (``idp_base_url``) is the value the seeded iota descriptor is rendered against, so the
    installed manifest's connector endpoints match this stack's IdP. The connector crypto
    reads the KEK/state-HMAC as STANDARD base64 (KEK to exactly 32 bytes), so mint padded
    standard-base64 keys."""
    resource_kwargs = {
        "marketplace_url": marketplace_service.base_url,
        "package_index_url": package_index.url,
        "idp_base_url": oauth_idp.base_url,
        "connectors_kek": base64.b64encode(secrets.token_bytes(32)).decode(),
        "connectors_state_hmac_key": base64.b64encode(secrets.token_bytes(32)).decode(),
    }
    yield from boot_stack(
        infra,
        tmp_path_factory.mktemp("marketplace-connectors"),
        build_marketplace_connectors_stack,
        resource_kwargs=resource_kwargs,
    )


@pytest.fixture(scope="module")
def marketplace_authz_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
) -> Iterator[TaiStack]:
    """The marketplace stack with access control ON and a seeded root key — the home
    of the declared-public route tier / per-method pin. Wired at the harness-run
    registry + fixture index exactly like ``marketplace_stack`` so its install door
    resolves and installs the fixture wheel; ``seed_auth=True`` seeds the root key the
    fenced install door authenticates with and pins the readiness probes public."""
    resource_kwargs = {
        "marketplace_url": marketplace_service.base_url,
        "package_index_url": package_index.url,
    }
    yield from boot_stack(
        infra,
        tmp_path_factory.mktemp("marketplace-authz"),
        build_marketplace_authz_stack,
        resource_kwargs=resource_kwargs,
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def marketplace_skills_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
    oauth_idp: OAuthIdp,
) -> Iterator[TaiStack]:
    """The sessions stack wired at the harness-run registry + fixture index — the home of the installed skill's
    lifecycle, from its install to a session built with its files. Its kinds' connections ride random connector
    keys and the stub sign-in service, as the sessions stack's do; seeded with a root key (``seed_auth=True``)."""
    resource_kwargs = {
        "marketplace_url": marketplace_service.base_url,
        "package_index_url": package_index.url,
        "idp_base_url": oauth_idp.base_url,
        "connectors_kek": base64.b64encode(secrets.token_bytes(32)).decode(),
        "connectors_state_hmac_key": base64.b64encode(secrets.token_bytes(32)).decode(),
    }
    yield from boot_stack(
        infra,
        tmp_path_factory.mktemp("marketplace-skills"),
        build_marketplace_skills_stack,
        resource_kwargs=resource_kwargs,
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def marketplace_no_store_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
) -> Iterator[TaiStack]:
    """The marketplace stack with no storage provider, wired at the harness-run registry + fixture index."""
    resource_kwargs = {
        "marketplace_url": marketplace_service.base_url,
        "package_index_url": package_index.url,
    }
    yield from boot_stack(
        infra,
        tmp_path_factory.mktemp("marketplace-nostore"),
        build_marketplace_no_store_stack,
        resource_kwargs=resource_kwargs,
    )
