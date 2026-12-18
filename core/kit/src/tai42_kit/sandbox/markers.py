"""The kit's markers: the facts every object a provider makes carries, one name per fact on every provider.

A provider carries them in its own form, whole: labels, annotations or the fields of a record. A
compute's say which session it serves, a durable disk's which key it holds the files of, an environment
object's which prepared environment it is.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, ValidationError
from tai42_contract.sandbox import SandboxDurability, SandboxError, SandboxNetwork, SandboxSessionSpec

# The presence marker's name, and the namespace of every other one.
MARKER_SANDBOX = "tai42.sandbox"
# The presence marker by name with its value, as every object a provider makes carries it.
PRESENCE_MARKER: Final[Mapping[str, str]] = MappingProxyType({MARKER_SANDBOX: "1"})
MARKER_WORKSPACE = "tai42.sandbox.workspace"
MARKER_ROW = "tai42.sandbox.row"
MARKER_DURABILITY = "tai42.sandbox.durability"
MARKER_NETWORK = "tai42.sandbox.network"
MARKER_WAY_HOSTS = "tai42.sandbox.way_hosts"
MARKER_ENVIRONMENT = "tai42.sandbox.environment"


class ComputeMarkers(BaseModel):
    """The markers of an object a create made for a session.

    ``row_id`` is the ledger id of the row whose compute the object is, ``None`` on an object made
    beside that compute. ``way_hosts`` are the addresses its create resolved the session's way hosts to.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    kind: Literal["compute"] = "compute"
    workspace_key: str
    row_id: str | None
    durability: SandboxDurability
    network: SandboxNetwork
    way_hosts: tuple[str, ...] = ()

    @classmethod
    def of_session(
        cls, *, workspace_key: str, row_id: str, spec: SandboxSessionSpec, way_hosts: tuple[str, ...] = ()
    ) -> Self:
        """The markers of the compute of the session ``row_id`` on ``workspace_key``, brought up from ``spec``."""
        return cls(
            workspace_key=workspace_key,
            row_id=row_id,
            durability=spec.durability,
            network=spec.network,
            way_hosts=way_hosts,
        )

    @property
    def key(self) -> str:
        """The key the object is named from."""
        return self.workspace_key

    @property
    def owner(self) -> str:
        """Whose object it is, in words."""
        return f"workspace {self.workspace_key}"

    def as_text(self) -> dict[str, str]:
        """The markers by name, each value as text; one with no value is absent."""
        text = {
            **PRESENCE_MARKER,
            MARKER_WORKSPACE: self.workspace_key,
            MARKER_DURABILITY: self.durability,
            MARKER_NETWORK: self.network,
        }
        if self.row_id is not None:
            text[MARKER_ROW] = self.row_id
        if self.way_hosts:
            text[MARKER_WAY_HOSTS] = ",".join(self.way_hosts)
        return text

    @classmethod
    def from_text(cls, text: Mapping[str, str], *, carrier: str) -> Self:
        """The markers ``text`` holds, as :meth:`as_text` wrote them on the object ``carrier`` names.

        Raises :class:`~tai42_contract.sandbox.SandboxError` naming ``carrier`` where ``text`` does not
        hold the markers of a compute.
        """
        fields: dict[str, object] = {
            field: text[marker]
            for field, marker in (
                ("workspace_key", MARKER_WORKSPACE),
                ("durability", MARKER_DURABILITY),
                ("network", MARKER_NETWORK),
            )
            if marker in text
        }
        try:
            return cls.model_validate({**fields, "row_id": text.get(MARKER_ROW), "way_hosts": way_hosts_of(text)})
        except ValidationError as exc:
            raise SandboxError(f"{carrier} does not carry the kit's markers of a compute: {exc}") from exc


def way_hosts_of(text: Mapping[str, str]) -> tuple[str, ...]:
    """The way-host addresses the markers ``text`` hold, as :meth:`ComputeMarkers.as_text` wrote them."""
    value = text.get(MARKER_WAY_HOSTS)
    return tuple(value.split(",")) if value else ()


class DiskMarkers(BaseModel):
    """The markers of a durable disk of the key ``workspace_key``."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    workspace_key: str

    def as_text(self) -> dict[str, str]:
        """The markers by name, each value as text."""
        return {**PRESENCE_MARKER, MARKER_WORKSPACE: self.workspace_key, MARKER_DURABILITY: "persistent"}


class EnvironmentMarkers(BaseModel):
    """The markers of an object that is a prepared environment, or the compute preparing one."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    kind: Literal["environment"] = "environment"
    cache_key: str

    @property
    def key(self) -> str:
        """The key the object is named from."""
        return self.cache_key

    @property
    def owner(self) -> str:
        """Whose object it is, in words."""
        return f"prepared environment {self.cache_key}"

    def as_text(self) -> dict[str, str]:
        """The markers by name, each value as text."""
        return {**PRESENCE_MARKER, MARKER_ENVIRONMENT: self.cache_key}
