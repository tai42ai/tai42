"""The stack a published app runs on over the live engine, its image, and an app as a case publishes and visits it."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from tai42_e2e.booting import boot_stack, connector_keys
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import build_sessions_stack
from tai42_e2e.publications import (
    PUBLICATIONS_PATH,
    app_start,
    create_publication,
    grant_not_live,
    publication_name,
    publication_path,
    publish_app,
    put_folder,
    visit,
)
from tai42_e2e.sandbox_engine import engine_provider_env, sandbox_profile
from tai42_e2e.sandbox_profiles import create_sandbox_profile
from tai42_e2e.session_setup import close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import Infra, StackConfig, StackResources
from tai42_e2e.variants import Variants
from tai42_e2e.waiting import wait_for_async

from ._command_support import SHORT_IDLE_SECONDS, engine

#: The image an app runs in, which holds the ``python3`` its start command and the platform's way to its port need.
#: Pinned by digest so it cannot float across a pull, and pulled by the inner engine from the Docker Hub mirror.
APP_IMAGE = (
    "mirror.gcr.io/library/python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f"
)

#: The port every app here listens on, in whichever sandbox it runs.
APP_PORT = 8000

#: What each start of an app adds to its data, a file outside its version's folder.
STARTED = "started\n"

_FOLDER = "site"

# The server serves the workspace, so a visitor reads the version's page and the app's data alike, and keeps a
# connection open from one request to the next.
_START = f"mkdir -p ../data; echo started >> ../data/starts; {app_start(APP_PORT)} --protocol HTTP/1.1 --directory .."

# The bound of one file transfer. A sandbox's idle time starts at the latest moment a command may run to, so this
# bound and the idle time together lie inside the wait for its sleep.
_TRANSFER_BOUND_SECONDS = 30

# Bounds the wait for an app's sleep: the platform's own commands in its sandbox, a minute each, then its idle time.
_SLEEP_DEADLINE = 120.0


def docker_publishing_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack over the docker provider on the live engine, an idle sandbox slept within a second.

    A template's environment may name :data:`APP_IMAGE` there, and no other image.
    """
    base = build_sessions_stack(res, variants)
    env = {
        **base.env,
        **engine_provider_env(sandbox_profile()),
        "SANDBOX_DOCKER_REAP_INTERVAL_SECONDS": "1",
        "TAI_SANDBOX_FILE_TRANSFER_TIMEOUT_SECONDS": str(_TRANSFER_BOUND_SECONDS),
        "TAI_SANDBOX_IMAGES": json.dumps([APP_IMAGE]),
    }
    manifest = {**base.manifest, "sandbox_module": "tai42_sandbox_docker.provider"}
    return replace(base, name="publishing-docker", manifest=manifest, env=env)


async def _pull_app_image() -> None:
    async with engine() as docker:
        await docker.images.pull(from_image=APP_IMAGE)


def booted_docker_publishing_stack(infra: Infra, root: Path) -> Iterator[TaiStack]:
    """The stack of :func:`docker_publishing_stack`, the engine holding the apps' image before any case runs."""
    asyncio.run(_pull_app_image())
    yield from boot_stack(infra, root, docker_publishing_stack, resource_kwargs=connector_keys(), seed_auth=True)


@dataclass(frozen=True)
class App:
    """An app publication, its owner's client and the session its versions are published from."""

    api: ApiClient
    name: str
    session: str

    async def publish(self, page: str, **options: Any) -> dict[str, Any]:
        """Publish a version whose page is ``page``, as :func:`~tai42_e2e.publications.publish_app` answers it."""
        await put_folder(self.api, self.session, _FOLDER, {"index.html": page.encode()})
        return await publish_app(self.api, self.name, self.session, _FOLDER, port=APP_PORT, start=_START, **options)

    async def slept(self) -> None:
        """Wait until the live sandbox sleeps.

        The list is what is read: a read of the app itself runs a command in its sandbox, which keeps it awake.
        """

        async def asleep() -> bool:
            [publication] = (await self.api.get(PUBLICATIONS_PATH))["items"]
            return publication["app_state"] == "asleep"

        await wait_for_async(asleep, deadline=_SLEEP_DEADLINE, interval=1.0, message=f"the app {self.name} never slept")


@contextlib.asynccontextmanager
async def new_app(stack: TaiStack, uniq: Callable[[str], str]) -> AsyncIterator[App]:
    """An app with no version yet, its owner granted to publish without going live; its sandboxes end with it.

    Its sandboxes sleep after ``SHORT_IDLE_SECONDS`` idle.
    """
    owner = person_key(stack, uniq)
    await grant_not_live(stack.api(), owner.owner_id)
    profile = await create_sandbox_profile(
        stack.api(), uniq, shared_with=[owner.owner_id], idle_seconds=SHORT_IDLE_SECONDS
    )
    api, name = owner.api(stack.base_url()), publication_name(uniq)
    session = await opened(api, await template(api, uniq, environment={"image": APP_IMAGE}))
    await create_publication(api, name, "app", sandbox_profile=profile)
    try:
        yield App(api, name, session)
    finally:
        await api.delete(publication_path(name))
        await close(api, session)


async def _read(stack: TaiStack, url: str) -> str:
    """What the app answers a visitor at ``url``."""
    answer = await visit(stack, url)
    assert answer.status_code == 200, answer.text
    return answer.text


async def page_at(stack: TaiStack, address: str) -> str:
    """The page of the version the app at ``address`` runs, as a visitor reads it."""
    return await _read(stack, f"{address}/{_FOLDER}/index.html")


async def starts_at(stack: TaiStack, address: str) -> str:
    """The data of the app at ``address``, :data:`STARTED` once for each of its starts, as a visitor reads it."""
    return await _read(stack, f"{address}/data/starts")
