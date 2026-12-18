"""A stack the harness's tests build and never boot: the local infra's usual coordinates, the stubs unserved."""

from __future__ import annotations

from dataclasses import fields, replace
from typing import Any

from tai42_e2e import StackResources

#: A celery broker on a vhost nothing serves, for a manifest a backend variant reads it into.
UNSERVED_BROKER_URL = "amqp://tai42:tai42@127.0.0.1:5672/tai42_e2e_probe"

#: An address nothing listens on.
UNSERVED_URL = "http://127.0.0.1:1"


def never_booted_resources(**coordinates: Any) -> StackResources:
    """The required coordinates of a stack nobody boots, ``coordinates`` set over them."""
    base = StackResources(
        redis_idx=1,
        redis_url="redis://127.0.0.1:6379/1",
        probe_redis_url="redis://127.0.0.1:6379/0",
        pg_host="127.0.0.1",
        pg_port=5432,
        pg_user="postgres",
        pg_password="postgres",
        pg_db="tai42_e2e_probe",
        storage_root="/tmp/e2e-storage",
    )
    return replace(base, **coordinates)


def with_unserved_medium_stubs(res: StackResources) -> StackResources:
    """``res`` with every mock medium's recording stub at :data:`UNSERVED_URL`."""
    stubs = {f.name: UNSERVED_URL for f in fields(StackResources) if f.name.endswith(("_stub_base", "_api_base_url"))}
    return replace(res, **stubs)
