"""``PluginItem`` — one installable item in a plugin's ``provides`` index."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)

from tai42_contract.connectors.providers import (
    SLUG_RE,
    ConnectorDescriptor,
    item_connector_refusal,
    read_item_connector,
)
from tai42_contract.manifest import MCPConfig
from tai42_contract.plugins.bindings import DATA_BLOCK_BY_KIND, KIND_MARKS, KindMark, PluginItemKind
from tai42_contract.plugins.field_validation import (
    ITEM_NAME_RE,
    MODULE_RE,
    TAG_RE,
    check_one_line,
    check_package_dir,
    check_tags,
)
from tai42_contract.plugins.routes import RoutesDecl


class ItemSetting(BaseModel):
    """One setting an item declares: its ``key``, the environment variable its value is read from.

    The ``key`` is an ``!ENV`` marker's variable, or a settings field's environment name: its
    prefix and field, or its alias.

    ``secret`` marks a value masked in views and never logged; a secret setting states what it
    stands for — ``stands_for: deployment``, a value that describes the deployment itself. An
    account's value is never a setting: it is a field of the item's connector.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(min_length=1)
    secret: bool = False
    stands_for: Literal["deployment"] | None = None


class SkillBlock(BaseModel):
    """A ``skill`` item's block: ``path``, the skill's folder relative to the plugin's import package.

    The contract validates the path's shape alone; the folder's files are the installed side's.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str) -> str:
        return check_package_dir(value, field="skill path")


class PluginItem(BaseModel):
    """One installable item in a plugin's ``provides`` index.

    ``module`` is the import path whose import side-effect registers the item
    (or, for env-selected kinds, the module the selecting seam imports); the
    installer patches it into the manifest per ``KIND_MANIFEST_BINDINGS``.

    The item shape is table-driven on ``KIND_MANIFEST_BINDINGS`` (a model
    validator enforces it, loud both ways): a data-payload kind carries exactly
    the declarative block :data:`DATA_BLOCK_BY_KIND` names for it — ``mcp``
    transport config for ``mcp-server``, the :class:`SkillBlock` for ``skill`` —
    and no ``module``; every module-payload
    kind carries ``module`` and no data block. An ``mcp-server`` item that ships a
    connector serves its connector's sub-services and carries no ``mcp`` block.

    An item of a capability kind declares at most one connector, in one of two
    forms: ``connector``, the block it ships, or ``uses_connector``, the ``id`` of
    a connector another installed item ships. An ``agent-kind`` item that ships a
    connector may state ``signin_fallback_setting``, its kind's sign-in fall-back
    setting, readable without importing the kind's module; no other item declares it.
    ``settings`` declares the item's settings; a secret one states ``stands_for: deployment``.

    ``routes`` declares the item's HTTP mount: REQUIRED for ``kind: router``,
    OPTIONAL for ``kind: channel``, and FORBIDDEN (must be absent) for every
    other kind.

    ``group`` is an OPTIONAL logical family label the author may put on any item
    of any kind: items sharing a value belong to one family, and a consumer may
    summarize the ``provides`` index by group. It is purely a structural
    self-description of the plugin — cross-kind groups and single-member groups
    are both legal, and absent means the item stands alone. It carries a tag's
    charset discipline.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: PluginItemKind
    name: str
    module: str | None = None
    mcp: MCPConfig | None = None
    skill: SkillBlock | None = None
    connector: ConnectorDescriptor | None = None
    uses_connector: str | None = None
    signin_fallback_setting: str | None = Field(default=None, min_length=1)
    settings: list[ItemSetting] = Field(default_factory=list[ItemSetting])
    description: str
    tags: list[str] = Field(default_factory=list)
    group: str | None = None
    routes: RoutesDecl | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not ITEM_NAME_RE.fullmatch(value):
            raise ValueError(f"item name {value!r} must match {ITEM_NAME_RE.pattern}")
        return value

    @field_validator("module")
    @classmethod
    def _check_module(cls, value: str | None) -> str | None:
        # Presence is the model validator's concern (module is required for the
        # module-payload kinds, not the data-payload mcp-server); this
        # checks only shape when a value is given.
        if value is None:
            return None
        if not MODULE_RE.fullmatch(value):
            raise ValueError(f"module {value!r} must be a dotted Python import path")
        return value

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str) -> str:
        return check_one_line(value)

    @field_validator("tags")
    @classmethod
    def _check_item_tags(cls, value: list[str]) -> list[str]:
        return check_tags(value)

    @field_validator("connector", mode="wrap")
    @classmethod
    def _name_the_item(
        cls, value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
    ) -> ConnectorDescriptor | None:
        return read_item_connector(info.data.get("name"), value, handler)

    @field_validator("uses_connector")
    @classmethod
    def _check_uses_connector(cls, value: str | None) -> str | None:
        if value is not None and not SLUG_RE.match(value):
            raise ValueError(f"uses_connector {value!r} must match {SLUG_RE.pattern}")
        return value

    @field_validator("group")
    @classmethod
    def _check_group(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not TAG_RE.fullmatch(value):
            raise ValueError(f"group {value!r} must match {TAG_RE.pattern}")
        return value

    def _check_module_item_shape(self) -> None:
        # A module-payload kind carries ``module`` and no data block.
        if self.module is None:
            raise ValueError(f"kind {self.kind.value!r} requires 'module'")
        for block in DATA_BLOCK_BY_KIND.values():
            if getattr(self, block) is not None:
                raise ValueError(f"kind {self.kind.value!r} must not set {block!r}")

    def _check_data_item_shape(self, expected_block: str) -> None:
        # A data-payload kind carries exactly the block :data:`DATA_BLOCK_BY_KIND`
        # names for it and no ``module`` (nor any other data block).
        if self.module is not None:
            raise ValueError(f"kind {self.kind.value!r} must not set 'module'")
        for block in DATA_BLOCK_BY_KIND.values():
            if block != expected_block and getattr(self, block) is not None:
                raise ValueError(f"kind {self.kind.value!r} must not set {block!r}")
        if self.kind is PluginItemKind.MCP_SERVER:
            self._check_mcp_server_block()
        elif getattr(self, expected_block) is None:
            raise ValueError(f"kind {self.kind.value!r} requires {expected_block!r}")

    def _check_mcp_server_block(self) -> None:
        # An mcp-server item that ships a connector with sub-services serves them
        # instead of an ``mcp`` block; any other names a reachable transport.
        serves_connector = self.connector is not None and bool(self.connector.sub_services)
        if serves_connector:
            if self.mcp is not None:
                raise ValueError(
                    f"kind {self.kind.value!r} that ships a connector with sub-services serves them and must "
                    "not set 'mcp'"
                )
            return
        if self.mcp is None:
            raise ValueError(f"kind {self.kind.value!r} requires 'mcp'")
        # A static mcp-server spec must name a reachable transport: MCPConfig permits
        # zero-transport only for runtime entries built empty then mutated, so require it
        # loudly at the plugin boundary; its own validator guarantees at MOST one of
        # url/uds/command, this adds the at-least-one requirement.
        if self.mcp.url is None and self.mcp.uds is None and self.mcp.command is None:
            raise ValueError(f"kind {self.kind.value!r} 'mcp' must declare a transport (url/uds/command)")

    def _check_connector_forms(self) -> None:
        # One connector, in one of two forms, on no infrastructure kind; its ids and ways sound.
        if self.connector is not None and self.uses_connector is not None:
            raise ValueError(f"plugin item {self.name}: ships a connector and uses one; an item declares one connector")
        if (self.connector is not None or self.uses_connector is not None) and KIND_MARKS[
            self.kind
        ] is KindMark.INFRASTRUCTURE:
            raise ValueError(
                f"plugin item {self.name}: kind {self.kind.value!r} is infrastructure and carries no connector"
            )
        if self.connector is not None:
            refusal = item_connector_refusal(self.name, self.connector)
            if refusal is not None:
                raise ValueError(refusal)
            self._check_way_hosts_owner(self.connector)
            self._check_way_settings(self.connector)

    def _check_way_hosts_owner(self, connector: ConnectorDescriptor) -> None:
        # A way's hosts are reached by an agent kind's sessions: only its sign-in connector declares them.
        if self.kind is PluginItemKind.AGENT_KIND:
            return
        for way in connector.ways:
            if way.hosts:
                raise ValueError(
                    f"plugin item {self.name}: connector {connector.id} way {way.id} declares hosts, "
                    "which only an agent kind's sign-in connector declares"
                )

    def _check_way_settings(self, connector: ConnectorDescriptor) -> None:
        declared = {setting.key for setting in self.settings}
        for way in connector.ways:
            if way.setting is not None and way.setting not in declared:
                raise ValueError(
                    f"plugin item {self.name}: connector {connector.id} way {way.id} names setting {way.setting}, "
                    "which the item does not declare"
                )

    def _check_signin_fallback_owner(self) -> None:
        if self.signin_fallback_setting is None:
            return
        if self.kind is not PluginItemKind.AGENT_KIND or self.connector is None:
            raise ValueError(
                f"plugin item {self.name}: signin_fallback_setting {self.signin_fallback_setting}, "
                "which only an agent-kind item shipping a connector declares"
            )

    def _check_settings(self) -> None:
        keys = [setting.key for setting in self.settings]
        if len(keys) != len(set(keys)):
            raise ValueError(f"plugin item {self.name}: a setting is declared twice")
        for setting in self.settings:
            if setting.secret and setting.stands_for is None:
                raise ValueError(
                    f"plugin item {self.name}: secret setting {setting.key} stands for nothing declared; a value "
                    "that describes the deployment is marked stands_for: deployment, an account's value is a "
                    "connector field"
                )

    def _check_routes_shape(self) -> None:
        # ``routes`` is required for a router, optional for a channel, forbidden elsewhere.
        if self.kind is PluginItemKind.ROUTER:
            if self.routes is None:
                raise ValueError(f"kind {self.kind.value!r} requires 'routes'")
        elif self.kind is not PluginItemKind.CHANNEL and self.routes is not None:
            raise ValueError(f"kind {self.kind.value!r} must not set 'routes'")

    @model_validator(mode="after")
    def _shape_by_kind(self) -> PluginItem:
        # Table-driven on the payload axis: a data kind carries exactly the
        # block :data:`DATA_BLOCK_BY_KIND` names for it and no ``module``; a
        # module kind carries ``module`` and no data block. Then the routes rule.
        expected_block = DATA_BLOCK_BY_KIND.get(self.kind)
        if expected_block is None:
            self._check_module_item_shape()
        else:
            self._check_data_item_shape(expected_block)
        self._check_routes_shape()
        self._check_connector_forms()
        self._check_signin_fallback_owner()
        self._check_settings()
        return self
