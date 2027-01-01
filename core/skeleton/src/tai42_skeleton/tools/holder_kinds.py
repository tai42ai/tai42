"""The ``ReferenceHolder`` kinds the platform's own referees and gates answer, each with its feature tag.

A plugin declares its own kinds; these are the platform's. A kind's tag is the feature tag of
the operations that list holders of that kind; a kind whose holders are records of an owned kind
names that kind's key. A caller whose role may not read a kind's tag, or who may not read a
holder's record, reads those holders as a count. Where a kind's ``name`` or ``locator`` carries
more than the holder's own name, the constant says so.
"""

from __future__ import annotations

from typing import Final, NamedTuple

from tai42_contract.backend.scheduling import SCHEDULE_KIND
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.conversations.routes import ROUTE_KIND
from tai42_contract.hooks.models import HOOK_KIND
from tai42_contract.ownership import OwnedKind
from tai42_contract.presets import PRESET_KIND
from tai42_contract.publications import PUBLICATION_KIND
from tai42_contract.sessions import AGENT_TEMPLATE_KIND
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND, STATE_KIND, STATE_TEMPLATE_KIND
from tai42_contract.tools import ReferenceHolder


class HolderKind(NamedTuple):
    """A holder kind, the feature tag its holders live under, and the owned kind whose records they are."""

    kind: str
    tag: str
    owned_kind: str | None = None

    def holder(self, *, name: str, summary: str, locator: dict[str, str | int] | None = None) -> ReferenceHolder:
        """One holder of this kind under this kind's tag."""
        return ReferenceHolder(
            kind=self.kind, tag=self.tag, name=name, locator=locator or {}, summary=summary, owned_kind=self.owned_kind
        )


def _record_holder(kind: str, owned: OwnedKind) -> HolderKind:
    """The holder kind of ``owned``'s records: its tag is the feature their doors sit under."""
    return HolderKind(kind, owned.feature, owned.key)


#: A stored preset that holds the name (composes it). ``name`` is the preset.
PRESET: Final = _record_holder("preset", PRESET_KIND)
#: One version of a stored preset. ``name`` is the preset; locator ``version``.
PRESET_VERSION: Final = _record_holder("preset version", PRESET_KIND)
#: A hook. ``name`` is the hook.
HOOK: Final = _record_holder("hook", HOOK_KIND)
#: A schedule. ``name`` is the schedule.
SCHEDULE: Final = _record_holder("schedule", SCHEDULE_KIND)
#: A conversation route. ``name`` is the route.
CONVERSATION_ROUTE: Final = _record_holder("conversation route", ROUTE_KIND)
#: A conversation target config. ``name`` is the target name; locator ``target_kind``.
CONVERSATION_CONFIG: Final = HolderKind("conversation config", "conversations")
#: An agent template. ``name`` is the agent.
AGENT: Final = _record_holder("agent", AGENT_TEMPLATE_KIND)
#: A publication. ``name`` is the publication.
PUBLICATION: Final = _record_holder("publication", PUBLICATION_KIND)
#: A sub-MCP app. ``name`` is its slug.
SUB_MCP_APP: Final = HolderKind("sub-MCP app", "sub-mcp")
#: Connections of a connector, or a shared one its users go on with. ``name`` is the connector, its connections counted
#: in locator ``count``; or the shared connection.
CONNECTION: Final = HolderKind("connection", "connections")
#: A custom connector. ``name`` is its connector id.
CUSTOM_CONNECTOR: Final = _record_holder("connector", CUSTOM_CONNECTOR_KIND)
#: The manifest's tool-extensions map entry. ``name`` is the tool the entry is keyed on.
TOOL_EXTENSIONS: Final = HolderKind("tool extensions", "extensions")
#: Open parks resuming into a tool. ``name`` is the tool; locator ``count``.
PARKED_INTERACTIONS: Final = HolderKind("parked interactions", "interactions")
#: Answered continuations awaiting redelivery into a tool. ``name`` is the tool; locator ``count``.
ANSWERED_CONTINUATIONS: Final = HolderKind("answered continuations", "interactions")
#: State records under a ``tool`` target. ``name`` is the tool; locator ``count``.
STATE_RECORDS: Final = HolderKind("state records", "states")
#: One outstanding pending state save. ``name`` is the save's id; locator ``status``.
PENDING_SAVE: Final = HolderKind("pending save", "states")
#: A media conversion by the tool. ``name`` is its pair of formats as a person reads it; locator ``list`` (``own``, the
#: caller's, or ``everyone``) and ``tool``. Other people's own are one holder: ``name`` is the tool; locator ``count``.
MEDIA_CONVERSION: Final = HolderKind("media conversion", "media-formats")
#: A setting that names the tool or the stored template. ``name`` is the setting's environment variable.
SETTING: Final = HolderKind("setting", "config")
#: A state declaration. ``name`` is the state.
STATE_DECLARATION: Final = _record_holder("state declaration", STATE_KIND)
#: A state template document. ``name`` is the template.
STATE_TEMPLATE: Final = _record_holder("state template", STATE_TEMPLATE_KIND)
#: An uploaded jq library file. ``name`` is its key.
JQ_LIBRARY_FILE: Final = _record_holder("jq library file", JQ_LIBRARY_FILE_KIND)
#: An access-control policy row minted as an api key. ``name`` is the key's user id.
API_KEY: Final = HolderKind("api key", "access-control")
#: An access-control policy row of a principal. ``name`` is the principal's user id.
PRINCIPAL: Final = HolderKind("principal", "access-control")
#: A role. ``name`` is the role.
ROLE: Final = HolderKind("role", "access-control")

__all__ = [
    "AGENT",
    "ANSWERED_CONTINUATIONS",
    "API_KEY",
    "CONNECTION",
    "CONVERSATION_CONFIG",
    "CONVERSATION_ROUTE",
    "CUSTOM_CONNECTOR",
    "HOOK",
    "JQ_LIBRARY_FILE",
    "MEDIA_CONVERSION",
    "PARKED_INTERACTIONS",
    "PENDING_SAVE",
    "PRESET",
    "PRESET_VERSION",
    "PRINCIPAL",
    "PUBLICATION",
    "ROLE",
    "SCHEDULE",
    "SETTING",
    "STATE_DECLARATION",
    "STATE_RECORDS",
    "STATE_TEMPLATE",
    "SUB_MCP_APP",
    "TOOL_EXTENSIONS",
    "HolderKind",
]
