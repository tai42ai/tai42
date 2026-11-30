"""``InstalledConnector`` — a connector an installed item ships, as the manifest lists it."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from tai42_contract.connectors.providers import ConnectorCardinality, ConnectorDescriptor, connector_ways_refusal
from tai42_contract.urls import check_web_url


class InstalledConnector(BaseModel):
    """One installed item's connector: the item's name, its display, its cardinality and the connector block.

    ``cardinality`` is the one the item's kind gives (``tai42_contract.plugins.connector_cardinality``),
    written by the install; ``display_name``, ``description`` and ``icon_url`` are the item's words
    in the directory of installed services.
    """

    model_config = ConfigDict(extra="forbid")

    item: str
    cardinality: ConnectorCardinality
    display_name: str
    description: str = ""
    icon_url: str | None = None
    connector: ConnectorDescriptor

    @field_validator("icon_url")
    @classmethod
    def _check_icon_url(cls, value: str | None) -> str | None:
        return None if value is None else check_web_url(value, field="icon_url", schemes=("https",))

    @model_validator(mode="after")
    def _check_ways(self) -> InstalledConnector:
        refusal = connector_ways_refusal(self.item, self.connector)
        if refusal is not None:
            raise ValueError(refusal)
        return self


__all__ = ["InstalledConnector"]
