"""Per-feature sub-protocols composed by :class:`~tai42_contract.app.TaiApp`.

One ``Protocol`` per feature area, grouped by subsystem into sibling modules. The app
members are partitioned across these — each member lives in exactly one, save the shared
leaf names: ``store`` (:class:`AppVersioning` + :class:`AppPresets` + :class:`AppToolMeta`)
``register`` (:class:`AppWebhookVerifiers` + :class:`AppChannels` + :class:`AppOwnership` +
:class:`AppAgentKinds` + :class:`AppPageKinds`) and ``get`` (:class:`AppWebhookVerifiers` +
:class:`AppChannels` + :class:`AppAgentKinds`).
Vendor return types follow the ``TYPE_CHECKING`` rule.
"""

from __future__ import annotations

from tai42_contract.app.facets.authoring import AppPresets, AppToolMeta, AppVersioning
from tai42_contract.app.facets.compute import AppCompute
from tai42_contract.app.facets.execution import (
    AppAgentKinds,
    AppBackends,
    AppExtensions,
    AppSandboxes,
    AppStorage,
)
from tai42_contract.app.facets.integrations import AppAccounts, AppConnectors
from tai42_contract.app.facets.interactions import AppInteractions
from tai42_contract.app.facets.media import AppMedia
from tai42_contract.app.facets.messaging import (
    AppChannels,
    AppConversations,
    AppWebhookVerifiers,
    PendingMessage,
)
from tai42_contract.app.facets.ownership import AppOwnership
from tai42_contract.app.facets.publications import AppPageKinds
from tai42_contract.app.facets.routing import (
    AppHttp,
    DeclaredRouteMetadata,
    HostedUiPaths,
    RateLimitBudget,
    RouteAction,
)
from tai42_contract.app.facets.runtime import (
    AppAdmin,
    AppBackup,
    AppClients,
    AppConfig,
    AppLifecycle,
    AppMonitoring,
    AppSubApp,
)
from tai42_contract.app.facets.states import AppStates
from tai42_contract.app.facets.tools import AppTools

__all__ = [
    "AppAccounts",
    "AppAdmin",
    "AppAgentKinds",
    "AppBackends",
    "AppBackup",
    "AppChannels",
    "AppClients",
    "AppCompute",
    "AppConfig",
    "AppConnectors",
    "AppConversations",
    "AppExtensions",
    "AppHttp",
    "AppInteractions",
    "AppLifecycle",
    "AppMedia",
    "AppMonitoring",
    "AppOwnership",
    "AppPageKinds",
    "AppPresets",
    "AppSandboxes",
    "AppStates",
    "AppStorage",
    "AppSubApp",
    "AppToolMeta",
    "AppTools",
    "AppVersioning",
    "AppWebhookVerifiers",
    "DeclaredRouteMetadata",
    "HostedUiPaths",
    "PendingMessage",
    "RateLimitBudget",
    "RouteAction",
]
