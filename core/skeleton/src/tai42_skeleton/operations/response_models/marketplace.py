"""Response models for the marketplace operations: inventory, advisories, install, uninstall and upgrade."""

from __future__ import annotations

from pydantic import BaseModel, Field, JsonValue
from tai42_contract.app.responses import ApplyResponse, AwaitingWorker, RecycleRoll
from tai42_contract.connectors.providers import ConnectorNoun
from tai42_contract.plugins import PluginDelivery, RouteMethod

from tai42_skeleton.marketplace.compat import CompatState, UpgradeOutcome


class CompatStatus(BaseModel):
    """An installed distribution's compatibility verdict against the running contract."""

    status: CompatState
    reason: str | None


class ItemRef(BaseModel):
    """One item a plugin's stored spec provides."""

    kind: str
    name: str


class InstalledRow(BaseModel):
    """One installed plugin with its update picture computed against the running contract.

    ``installed_at`` is ISO-8601; ``latest`` / ``incompatible_newer`` are ``null`` when none applies;
    ``delivery`` is ``package`` or ``descriptor``; ``route_mounts`` maps each route-carrying item name to
    its mounted base.
    """

    ref: str
    version: str
    source: str
    delivery: PluginDelivery
    installed_at: str
    latest: str | None
    update_available: bool
    incompatible_newer: str | None
    missing_upstream: bool
    compat: CompatStatus
    items: list[ItemRef]
    route_mounts: dict[str, str]


class InstalledInventory(BaseModel):
    """The installed inventory."""

    installed: list[InstalledRow]


class AdvisorySnapshot(BaseModel):
    """The advisory snapshot for the installed plugins.

    Each advisory row is an upstream registry object forwarded verbatim (its shape is owned by the
    registry); ``fetched_at`` is the ISO-8601 fetch time.
    """

    advisories: list[dict[str, JsonValue]]
    fetched_at: str


class MountedRoute(BaseModel):
    """One route an install/update mounted."""

    item: str
    full_path: str
    methods: list[RouteMethod]
    public: bool


class RouteCollision(BaseModel):
    """A declared route that clashes with an already-owned one."""

    item: str
    full_path: str
    methods: list[RouteMethod]
    conflict_owner: str
    conflict_path: str


class PublicRouteRow(BaseModel):
    """A public route as an acceptance row."""

    item: str
    full_path: str
    methods: list[RouteMethod]


class RequiredEnvVar(BaseModel):
    """An env var a plugin spec requires, with its derived secret-ness."""

    name: str
    secret: bool


class PreviewItemRoute(BaseModel):
    """One resolved route of a preview's route-carrying item."""

    path: str
    full_path: str
    methods: list[RouteMethod]
    public: bool


class PreviewItem(BaseModel):
    """One route-carrying item in an install/update preview, with its resolved and declared bases and routes."""

    item: str
    kind: str
    base: str
    default_base: str
    routes: list[PreviewItemRoute]


class InstallResult(BaseModel):
    """The install (and update) receipt.

    ``package`` is ``null`` for a descriptor-only plugin; ``advisories`` are the target's upstream advisory
    rows forwarded verbatim; ``notes`` are activation notes; ``reload`` is the manifest apply's fleet
    result; ``pip_output`` is ``null`` for a descriptor-only plugin; ``routes`` lists every route the
    operation mounted.
    """

    ref: str
    version: str
    package: str | None
    advisories: list[JsonValue]
    notes: list[str]
    reload: ApplyResponse
    pip_output: str | None
    routes: list[MountedRoute]


class InstallPreview(BaseModel):
    """A no-side-effect install/update preview.

    The resolved routes per item, the collisions against the live registry, the public rows requiring
    acceptance, the ``new_public_routes`` an update has not already approved, the required and missing
    env vars, and the delivery form.
    """

    ref: str
    version: str
    items: list[PreviewItem]
    collisions: list[RouteCollision]
    public_routes: list[PublicRouteRow]
    new_public_routes: list[PublicRouteRow]
    requires_public_acceptance: bool
    required_env: list[RequiredEnvVar]
    missing_env: list[str]
    delivery: PluginDelivery


class EndedConnector(BaseModel):
    """A connector the uninstalled plugin shipped, and how many of its connections the uninstall revoked."""

    connector_id: str
    display_name: str
    noun: ConnectorNoun
    revoked_connections: int


class UninstallResult(BaseModel):
    """The uninstall receipt.

    ``manifest_written`` is whether the manifest was written (a re-run writes it again even when
    the plugin's entries are already gone); ``reload`` is ``null`` when nothing was written.
    ``notes`` are removal notes (e.g. orphaned env vars left in place); ``connectors_ended`` lists
    each connector the plugin shipped.
    """

    ref: str
    uninstalled: bool
    manifest_written: bool
    reload: ApplyResponse | None
    notes: list[str]
    connectors_ended: list[EndedConnector]


class UpgradeRow(BaseModel):
    """One ref's upgrade-all outcome.

    ``outcome`` is one of ``upgraded`` / ``up-to-date`` / ``no-compatible-version`` / ``failed``;
    ``detail`` is its human-readable note. ``span_release_error`` is ``null`` when the ref wrote nothing
    or each config write the ref landed released everything it held after the persist; otherwise each
    failed release named with its error, joined with ``"; "`` in write order — an ``upgraded`` ref's
    manifest write, or a ``failed`` ref's forward write and the restore writes of its unwind. Those writes
    stand, but what failed to release may stay held until the writer process exits, so a later write can
    block or be refused until then.
    """

    ref: str
    outcome: UpgradeOutcome
    detail: str
    span_release_error: str | None


class UpgradeAllResult(BaseModel):
    """The complete per-ref upgrade-all report and the one fleet recycle roll the batch settled.

    ``recycle`` is the roll over the workers the batch's latest reload report says need a restart
    (``null`` when the roll had no worker to visit — every worker's reload confirmed no recycle-class
    key, or the only ones naming one were refused at their epoch build or are the writer whose own restart
    cannot follow as its exit — or the batch reloaded nothing); ``awaiting_respawn`` the workers still
    awaiting a respawn after it. ``roll_deferred`` is ``true`` when the roll was handed to the
    worker ``roll_deferred_to`` names, which carries it out after the reply (``recycle`` is
    ``null`` and ``awaiting_respawn`` empty); ``roll_deferred_to`` is ``null`` otherwise.
    """

    results: list[UpgradeRow]
    recycle: RecycleRoll | None = None
    awaiting_respawn: list[AwaitingWorker] = Field(default_factory=list)
    roll_deferred: bool = False
    roll_deferred_to: str | None = None
