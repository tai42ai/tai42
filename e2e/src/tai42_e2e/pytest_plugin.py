"""The published pytest plugin: session infra, the ``fresh_stack`` factory, the
variant-run identification, and the failure-diagnostics hook. It also registers
:mod:`tai42_e2e.timeout_failures`, the hooks that decide how a test's timeout fails it.

Registered as the ``tai42-e2e`` pytest11 entry point, so any repo that installs
``tai42-e2e`` gets these fixtures without copying conftest wiring. External stack
suites (a product shipping its own ``StackConfig`` builders) build on ``infra``
and ``fresh_stack`` exactly as this repo's own ``tests/conftest.py`` does.
"""

from __future__ import annotations

import os
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

import pytest

from tai42_e2e import diagnostics
from tai42_e2e.booting import allocate_and_build, target_stack
from tai42_e2e.harness import InfraUnavailableError, connect_infra
from tai42_e2e.manifests import build_core_stack
from tai42_e2e.selection import MARKERS, SelectionError, check_declarations, left_out_reason
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.target import Target, TargetError, check_needs, fetch_kinds, load_target
from tai42_e2e.tcprelay import TcpRelay
from tai42_e2e.topology import Infra, StackConfig, StackResources
from tai42_e2e.variants import Variants

pytest_plugins = ("tai42_e2e.timeout_failures",)


def gated_collect_ignore(gates: Mapping[str, bool]) -> list[str]:
    """``collect_ignore_glob`` entries for each opt-in suite dir whose gate is off.

    A conftest passes ``{"<dir>": <settings-flag>, ...}``; the ``<dir>/*`` glob is
    ignored at collection whenever its flag is ``False``, so a suite that needs an
    external prerequisite never imports until its flag is set."""
    return [f"{name}/*" for name, on in gates.items() if not on]


class RealSelectionError(Exception):
    """A ``TAI_E2E_REAL`` selection that cannot run as asked: a required credential
    is absent, or an inbound seam is selected without ``E2E_PUBLIC_BASE_URL``.
    Raised at collection, never downgraded to a skip or a silent mock — choosing
    mock is the operator's explicit lever (drop the seam from ``TAI_E2E_REAL``),
    never an automatic fallback."""


def assert_real_selection_ready(settings: HarnessSettings, environ: Mapping[str, str]) -> None:
    """The loud-fail gate for the REAL/MOCK switch. For every seam selected real,
    require its credentials (``REAL_SERVICES``) present in ``environ`` and, if any
    selected seam is inbound, require ``E2E_PUBLIC_BASE_URL``. Any gap raises
    :class:`RealSelectionError` naming the exact missing env vars and services.

    Distinct from ``gated_collect_ignore`` (which leaves opt-in suites out at collection): this
    is the additive loud-fail the switch introduces — a real leg never boots half
    configured."""
    problems: list[str] = []
    for service, missing in settings.missing_real_creds(environ).items():
        problems.append(f"{service}: missing required env var(s) {', '.join(missing)}")
    inbound = settings.real_inbound_services
    if inbound and not settings.public_base_url:
        problems.append(
            f"inbound real seam(s) {', '.join(sorted(inbound))} require E2E_PUBLIC_BASE_URL, which is unset"
        )
    # The storage seams are dual-knob: a ``storage-s3`` / ``storage-github`` name on
    # TAI_E2E_REAL passes the cred gate but runs the hermetic mock unless the storage
    # AXIS (TAI_E2E_STORAGE) is also set to the matching real variant. Fail loudly on
    # that mismatch rather than silently no-op back to the mock.
    problems.extend(settings.storage_axis_mismatches())
    if problems:
        raise RealSelectionError(
            "TAI_E2E_REAL selects real leg(s) that are not fully configured. "
            "Set the missing env vars, or drop the seam from TAI_E2E_REAL to run it mock:\n  " + "\n  ".join(problems)
        )


# The e2e target this pytest process drives, resolved once in ``pytest_configure``.
_target: Target | None = None

# Per reason, how many tests the run left out.
_left_out_key = pytest.StashKey[Counter[str]]()


def pytest_configure(config: pytest.Config) -> None:
    """Enforce the REAL/MOCK switch at session start (published to every repo that
    installs the plugin). With ``TAI_E2E_REAL`` empty this is a no-op, so the mock
    suite is byte-for-byte today's behavior; a real selection missing creds or the
    public base URL aborts here, before any stack boots, naming the gap.

    Registers the ``needs`` marker and the run's selection markers, and resolves the e2e
    target (``TAI_E2E_TARGET``): a named target is loaded and asked for its kinds once, here."""
    config.addinivalue_line(
        "markers",
        "needs(*facts): what the test needs from the stack it drives (see tai42_e2e.target); "
        "against an e2e target a test whose needs the target does not meet is left out of the run",
    )
    for line in MARKERS:
        config.addinivalue_line("markers", line)
    settings = HarnessSettings()
    assert_real_selection_ready(settings, os.environ)
    target: Target | None = None
    if settings.target is not None:
        try:
            target = fetch_kinds(load_target(settings.target, config.rootpath / "targets"))
        except TargetError as exc:
            pytest.exit(str(exc), returncode=1)
    global _target  # one target per pytest process, resolved here
    _target = target


def declared_needs(item: pytest.Item) -> list[str] | None:
    """The union of every ``needs`` marker applying to ``item``, or ``None`` when it
    carries none."""
    markers = list(item.iter_markers("needs"))
    if not markers:
        return None
    return [str(need) for marker in markers for need in marker.args]


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> Iterator[None]:
    """Check every collected test's declared needs and selection declarations against
    their vocabularies; then, once every other selection of the run (``-m``, ``-k``,
    sharding) has run, leave out of the run (deselect) each remaining test the run's
    settings do not select or the e2e target cannot serve, counting its reason for the
    terminal summary."""
    for item in items:
        try:
            check_needs(declared_needs(item) or [])
            check_declarations(item)
        except (TargetError, SelectionError) as exc:
            raise pytest.UsageError(f"{item.nodeid}: {exc}") from exc
    result = yield
    settings = HarnessSettings()
    target = _target
    kept: list[pytest.Item] = []
    left_out: list[pytest.Item] = []
    reasons: Counter[str] = Counter()
    for item in items:
        try:
            reason = left_out_reason(item, settings)
        except SelectionError as exc:
            raise pytest.UsageError(f"{item.nodeid}: {exc}") from exc
        if reason is None and target is not None:
            reason = target.unmet(declared_needs(item))
        if reason is None:
            kept.append(item)
        else:
            left_out.append(item)
            reasons[reason] += 1
    config.stash[_left_out_key] = reasons
    if left_out:
        config.hook.pytest_deselected(items=left_out)
        items[:] = kept
    return result


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    """State once, per reason, how many tests the run left out."""
    reasons = config.stash.get(_left_out_key, None)
    if not reasons:
        return
    against = "" if _target is None else f" against the e2e target {_target.url}"
    terminalreporter.section(f"left out of the run{against}")
    for reason, count in sorted(reasons.items()):
        terminalreporter.line(f"{count} {'test' if count == 1 else 'tests'}: {reason}")


def pytest_report_header() -> list[str]:
    """Stamp the variant triple this process runs under, and the e2e target when the
    run drives one, into the run header so a console log or CI artifact is
    self-identifying."""
    s = HarnessSettings()
    lines = [f"tai42-e2e variants: backend={s.backend} identity={s.identity} storage={s.storage}"]
    if _target is not None:
        lines.append(f"tai42-e2e target: {_target.url}")
    return lines


@pytest.fixture(scope="session", autouse=True)
def _stamp_variant_properties(record_testsuite_property: Callable[[str, object], None]) -> None:
    """Record the variant triple — and the e2e target when the run drives one — as
    junit testsuite properties so a CI xml artifact carries what produced it."""
    s = HarnessSettings()
    record_testsuite_property("tai42_e2e_backend", s.backend)
    record_testsuite_property("tai42_e2e_identity", s.identity)
    record_testsuite_property("tai42_e2e_storage", s.storage)
    if _target is not None:
        record_testsuite_property("tai42_e2e_target", _target.url)


@pytest.fixture(scope="session")
def harness_settings() -> HarnessSettings:
    return HarnessSettings()


@pytest.fixture(scope="session")
def infra(harness_settings: HarnessSettings) -> Iterator[Infra]:
    """Verify Redis + Postgres reachability (loudly, with the compose hint on
    failure), create the DDL-applied template DB, and expose the admin clients.
    Against an e2e target no store is connected."""
    try:
        infra = connect_infra(harness_settings, _target)
    except InfraUnavailableError as exc:
        pytest.exit(str(exc), returncode=1)
    try:
        yield infra
    finally:
        infra.redis.close()
        if infra.checkpoint_redis is not None:
            infra.checkpoint_redis.close()


@pytest.fixture
def fresh_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Callable[..., TaiStack]]:
    """A function-scoped factory for tests that mutate global stack state
    (restarts, config races, the CWD variants). Every stack it builds is torn
    down when the test ends."""
    booted: list[TaiStack] = []

    def make(
        builder: Callable[[StackResources, Variants], StackConfig] = build_core_stack,
        *,
        cwd_overrides: dict[str, str] | None = None,
        env_overrides: dict[str, str] | None = None,
        process_env_overrides: dict[str, dict[str, str]] | None = None,
        resource_kwargs: dict[str, Any] | None = None,
        relays: Sequence[TcpRelay] | None = None,
        allocate_checkpoint_db: bool = False,
    ) -> TaiStack:
        if infra.target is not None:
            stack = target_stack(infra)
            stack.boot()
            return stack
        root = tmp_path_factory.mktemp("fresh")
        # Relays the caller started to front this stack's stores: the stack adopts
        # them so teardown stops and leak-checks them, and an allocation/build
        # failure here stops them too rather than leaving a listener behind.
        owned_relays = list(relays or [])
        try:
            resources, config = allocate_and_build(infra, root, builder, resource_kwargs, allocate_checkpoint_db)
        except BaseException:
            for relay in owned_relays:
                relay.stop()
            raise
        if cwd_overrides or env_overrides or process_env_overrides:
            from dataclasses import replace

            # ``env_overrides`` joins the deployment env: each key reaches every process of the
            # stack through its process env, set by the deployment. ``process_env_overrides``
            # joins one named process's deployment env only.
            new_env = {**config.env, **(env_overrides or {})}
            new_process_env = {
                name: {**config.process_env.get(name, {}), **overrides}
                for name, overrides in (process_env_overrides or {}).items()
            }
            config = replace(
                config,
                env=new_env,
                process_env={**config.process_env, **new_process_env},
                cwd_overrides=cwd_overrides or config.cwd_overrides,
            )
        stack = TaiStack(config, infra, resources, root)
        for relay in owned_relays:
            stack.attach_relay(relay)
        try:
            stack.boot()
        except BaseException:
            # A boot failure must still reap the resources allocated above (stack DB, Redis
            # index, broker vhost lease); the stack is registered for teardown only after a
            # successful boot, and its boot has kept its evidence for this test's report.
            stack.teardown()
            raise
        booted.append(stack)
        # Track it so a failure in a fresh-stack test (restarts, config races,
        # CWD variants) attaches this stack's diagnostics to the report.
        diagnostics.register(stack)
        return stack

    try:
        yield make
    finally:
        errors: list[str] = []
        for stack in booted:
            diagnostics.unregister(stack)
            try:
                stack.teardown()
            except Exception as exc:
                errors.append(repr(exc))
        if errors:
            raise RuntimeError("fresh_stack teardown leaks: " + "; ".join(errors))


@pytest.fixture
def uniq() -> Callable[[str], str]:
    """A unique-name helper: ``uniq("preset")`` -> ``preset_<8hex>``. Tests share
    a stack, so every resource they create must be uniquely named."""

    def _uniq(prefix: str = "e2e") -> str:
        return f"{prefix}_{uuid.uuid4().hex[:8]}"

    return _uniq


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo) -> Iterator[None]:
    outcome = yield
    report = outcome.get_result()
    # Taken on every report, so a boot failure a test expected never reaches a later test's report.
    failed_boots = diagnostics.take_failed_boots()
    if report.failed and failed_boots:
        report.sections.append(("tai42-e2e failed boot diagnostics", failed_boots))
    if report.when == "call" and report.failed:
        dump = diagnostics.report()
        if dump:
            report.sections.append(("tai42-e2e stack diagnostics", dump))
