"""``InstalledConnector`` — a connector an installed item ships, as the manifest lists it."""

from __future__ import annotations

from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)

from tai42_contract.connectors.providers import (
    ConnectorCardinality,
    ConnectorDescriptor,
    item_connector_refusal,
    read_item_connector,
)
from tai42_contract.urls import check_web_url


class InstalledConnector(BaseModel):
    """One installed item's connector: the item's name, its plugin's, its display and the connector block.

    ``display_name``, ``description`` and ``icon_url`` are the item's words
    in the directory of installed services.
    """

    model_config = ConfigDict(extra="forbid")

    item: str
    plugin: str
    display_name: str
    description: str = ""
    icon_url: str | None = None
    connector: ConnectorDescriptor

    @field_validator("icon_url")
    @classmethod
    def _check_icon_url(cls, value: str | None) -> str | None:
        return None if value is None else check_web_url(value, field="icon_url", schemes=("https",))

    @field_validator("connector", mode="wrap")
    @classmethod
    def _name_the_item(
        cls, value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
    ) -> ConnectorDescriptor:
        return read_item_connector(info.data.get("item"), value, handler)

    @property
    def cardinality(self) -> ConnectorCardinality:
        """How many connections of the connector a principal may hold."""
        return self.connector.cardinality

    @model_validator(mode="after")
    def _check_connector(self) -> InstalledConnector:
        refusal = item_connector_refusal(self.item, self.connector)
        if refusal is not None:
            raise ValueError(refusal)
        return self


__all__ = ["InstalledConnector"]
