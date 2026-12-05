"""The request the backup router's ``POST`` doors read their JSON document from."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request

from .._http_requests import json_request


def backup_post(payload: dict[str, Any]) -> Request:
    """A ``POST`` carrying ``payload`` as JSON, its client gone once the body is read."""
    return json_request("POST", "/", body=payload, after_body="disconnect")
