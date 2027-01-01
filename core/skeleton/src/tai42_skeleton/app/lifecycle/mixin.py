"""The ``TaiMCP`` lifecycle mixin, composed from a construction/spine base and per-concern mixins."""

from tai42_skeleton.app.lifecycle.boot import BootMixin
from tai42_skeleton.app.lifecycle.boot_manifest import BootManifestMixin
from tai42_skeleton.app.lifecycle.bus_subscription import BusSubscriptionMixin
from tai42_skeleton.app.lifecycle.carried_roll import CarriedRollMixin
from tai42_skeleton.app.lifecycle.component_import import ComponentImportMixin
from tai42_skeleton.app.lifecycle.config_reload import ConfigReloadMixin
from tai42_skeleton.app.lifecycle.handlers import LifecycleHandlersMixin
from tai42_skeleton.app.lifecycle.lifespan import LifespanMixin
from tai42_skeleton.app.lifecycle.mcp_probe import McpProbeMixin
from tai42_skeleton.app.lifecycle.mcp_reload import McpReloadMixin
from tai42_skeleton.app.lifecycle.mcp_reprobe import McpReprobeMixin
from tai42_skeleton.app.lifecycle.router_modules import RouterModulesMixin
from tai42_skeleton.app.lifecycle.serving_core_access import ServingCoreAccessMixin
from tai42_skeleton.app.lifecycle.state import LifecycleState


class TaiMCPLifecycleMixin(
    ServingCoreAccessMixin,
    LifecycleHandlersMixin,
    BootManifestMixin,
    LifespanMixin,
    BusSubscriptionMixin,
    CarriedRollMixin,
    BootMixin,
    RouterModulesMixin,
    ComponentImportMixin,
    McpProbeMixin,
    McpReloadMixin,
    McpReprobeMixin,
    ConfigReloadMixin,
    LifecycleState,
):
    """The concrete app's lifecycle surface, composed from the per-concern mixins over the spine base.

    It carries no body of its own: construction is ``LifecycleState.__init__`` and
    every method comes from one owning mixin. Consumed by ``TaiMCP``
    (``app/server.py``) and the test doubles; ``_mcp_tools`` stays abstract for the
    concrete subclass to implement.
    """
