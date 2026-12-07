"""The model id a provider's client object carries."""

from typing import Any


def model_label(client: Any) -> str:
    """The model id/name ``client`` exposes, under whichever attribute its provider keeps it."""
    return (
        getattr(client, "model_name", None)
        or getattr(client, "model", None)
        or getattr(client, "model_id", "")
        or "model"
    )
