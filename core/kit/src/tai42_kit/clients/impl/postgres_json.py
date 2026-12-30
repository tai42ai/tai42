"""The json/jsonb read loader of the kit's own Postgres pools.

Writes are not touched: values are dumped by psycopg's default ``json.dumps``.
"""

from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import set_json_loads

from tai42_kit.utils.json_loads import platform_json_loads


async def configure_platform_json(conn: AsyncConnection[Any]) -> None:
    """Register :func:`platform_json_loads` for json and jsonb on ``conn`` only."""
    # A module-level function closing over nothing: psycopg caches the loader class
    # it builds for it by code object.
    set_json_loads(platform_json_loads, conn)
