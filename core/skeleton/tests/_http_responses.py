"""What a route handler's JSON response carries."""

from __future__ import annotations

import json
from typing import Any

from starlette.responses import Response


def response_json(response: Response) -> Any:
    """The JSON a route handler's response carries."""
    return json.loads(bytes(response.body))


def response_data(response: Response) -> Any:
    """The ``data`` of a route handler's JSON envelope."""
    return response_json(response)["data"]


def response_error(response: Response) -> Any:
    """The ``error`` of a route handler's JSON envelope."""
    return response_json(response)["error"]
