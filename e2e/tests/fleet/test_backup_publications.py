"""A backup of the publications, exported from one stack and restored onto a fresh second one.

The document carries the records and the settings, the archive the published files. The second stack boots once the
first is down: on the fake sandbox provider an app's port is the host's, and the restored app listens on the one its
version names.
"""

from __future__ import annotations

import functools
import io
import json
import re
import tarfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import pytest

from tai42_e2e import Infra, TaiStack
from tai42_e2e.booting import boot_seeded_stack, connector_keys
from tai42_e2e.channel_recordings import recording_route_body
from tai42_e2e.channel_stubs import FakeTwilio, FakeWhatsApp
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import build_bridge_publishing_stack
from tai42_e2e.manifests.feature_env import PUBLIC_HOST
from tai42_e2e.principals import create_principal
from tai42_e2e.publications import (
    NOTHING_HERE,
    NOTHING_PUBLISHED,
    PUBLICATIONS_PATH,
    app_start,
    assert_page,
    create_publication,
    files_page,
    grant_not_live,
    publication_name,
    publication_path,
    publish_app,
    publish_upload,
    put_folder,
    save_settings,
    visit,
)
from tai42_e2e.seeding import seed_bridge_authz
from tai42_e2e.session_setup import opened, template

pytestmark = pytest.mark.needs(
    "kind:publishing",
    "kind:sandbox",
    "kind:storage",
    "kind:versioning",
    "kind:identity",
    "kind:channels:web",
    "helper:channel-fake:twilio",
    "helper:channel-fake:whatsapp",
    "setting:two-stacks",
    "setting:router:backup",
    "setting:router:limits",
    "setting:seeded-access-control",
    "setting:agent-kind:e2e-fake-kind",
)

#: What a publication's owner is restored from: the account with its keys, and its grant to publish without going live.
_OWNER_SECTIONS = ["access_control", "person_limits"]
_RECORDS = "versioned_documents"
_SETTINGS = "publication_settings"
_ROUTES = "conversations"

_ARCHIVE_PATH = "/api/backup/publication-files"

#: The settings of a publication whose owner set nothing.
_DEFAULT_SETTINGS = {"tools": [], "sandbox_profile": None, "target": None, "domain": None}

_MANY = {f"part-{number // 100}/{number}.txt": f"file {number}".encode() for number in range(3000)}

#: The folder of a session an app is published from.
_APP_FOLDER = "site"

#: What a visitor got: the status, the ``ETag`` and the content.
type _Answer = tuple[int, str | None, bytes]

#: What a visitor got at each URL.
type _Answers = dict[str, _Answer]

#: Each publication by its name, with its versions, as its owner reads them.
type _Reads = dict[str, dict[str, Any]]


@dataclass(frozen=True)
class _Published:
    """What the first stack published: each publication's name, by its kind of content, and where a visitor reads it."""

    agent: str
    pages: str
    many: str
    app: str
    chat: str
    pages_address: str
    pages_domain: str
    pages_preview: str
    many_address: str
    app_address: str
    app_preview: str
    chat_address: str

    @property
    def names(self) -> tuple[str, ...]:
        return (self.pages, self.many, self.app, self.chat)

    @property
    def served_by_the_records(self) -> tuple[str, ...]:
        """The addresses that serve with no settings restored."""
        return (self.pages_address, self.pages_preview, self.many_address, self.app_address)

    @property
    def urls(self) -> tuple[str, ...]:
        return (*self.served_by_the_records, self.pages_domain, self.app_preview, self.chat_address)


@dataclass(frozen=True)
class _Backup:
    """A stack's backup: the document and the archive of the published files."""

    document: dict[str, Any]
    archive: bytes


def _page(text: str) -> dict[str, bytes]:
    return {"index.html": f"<h1>{text}</h1>".encode()}


def _keeping_start(port: int, word: str) -> str:
    """The start command of an app that adds the line ``word`` to a file outside its version's folder, then serves its
    folder on ``port``, that file at ``/data/starts``."""
    return f"mkdir -p ../data && ln -sfn ../data data && echo {word} >> data/starts && exec {app_start(port)}"


async def _publish_pages(owner: ApiClient, name: str, key_id: str) -> dict[str, str]:
    """A files publication whose live version is neither its first nor its last; where each of it is read."""
    domain = f"{name}.localhost"
    first = await publish_upload(owner, name, _page("the first pages"), kind="files")
    live = await publish_upload(owner, name, _page("the live pages"))
    staged = await publish_upload(owner, name, _page("the staged pages"), live="false")
    assert [version["version"] for version in (first, live, staged)] == [1, 2, 3]
    await save_settings(owner, name, tools=["e2e_echo"], runs_as=key_id, domain=domain)
    return {
        "pages_address": live["address"],
        "pages_domain": f"https://{domain}",
        "pages_preview": staged["preview_address"],
    }


async def _publish_app_with_test_version(
    owner: ApiClient, name: str, agent: str, *, port: int, test_port: int
) -> dict[str, str]:
    """An app live on ``port`` with a version under test on ``test_port``; where each is read."""
    session_id = await opened(owner, agent)
    await put_folder(owner, session_id, _APP_FOLDER, _page("the live app"))
    live = await publish_app(
        owner, name, session_id, _APP_FOLDER, port=port, start=_keeping_start(port, "archived"), live=True
    )
    await put_folder(owner, session_id, _APP_FOLDER, _page("the app under test"))
    test = await publish_app(owner, name, session_id, _APP_FOLDER, port=test_port, live=False)
    await save_settings(owner, name, tools=["e2e_echo"])
    return {"app_address": live["address"], "app_preview": test["preview_address"]}


async def _publish_chat(owner: ApiClient, name: str, agent: str, key_id: str) -> dict[str, str]:
    """The chat of a web route of the owner's, published; where it is read."""
    route = recording_route_body(
        channel="web", target_kind="agent", target_name=agent, runs_as=key_id, our_identity=f"{name}-line"
    )
    await owner.post(f"/api/conversations/{name}-route", json=route)
    chat = await create_publication(owner, name, "chat", target=f"{name}-line")
    return {"chat_address": chat["address"]}


async def _publish_all(
    owner: ApiClient, key_id: str, uniq: Callable[[str], str], app_port: Callable[[], int]
) -> _Published:
    pages, many, app, chat = (publication_name(uniq) for _ in range(4))
    agent = await template(owner, uniq)
    many_files = await publish_upload(owner, many, _MANY, kind="files")
    return _Published(
        agent=agent,
        pages=pages,
        many=many,
        app=app,
        chat=chat,
        many_address=many_files["address"],
        **await _publish_pages(owner, pages, key_id),
        **await _publish_app_with_test_version(owner, app, agent, port=app_port(), test_port=app_port()),
        **await _publish_chat(owner, chat, agent, key_id),
    )


async def _read(owner: ApiClient, name: str) -> dict[str, Any]:
    """The publication ``name`` and its versions as its owner reads them, no address with its port, which is the
    stack's own."""
    read = {
        "publication": await owner.get(publication_path(name)),
        "versions": await owner.get(publication_path(name, "/versions")),
    }
    return json.loads(re.sub(rf"({re.escape(PUBLIC_HOST)}):\d+", r"\1", json.dumps(read)))


async def _read_all(owner: ApiClient, names: Iterable[str]) -> _Reads:
    return {name: await _read(owner, name) for name in names}


async def _served(stack: TaiStack, urls: Iterable[str]) -> _Answers:
    """What a visitor gets at each of ``urls``."""
    answers = {url: await visit(stack, url) for url in urls}
    return {url: (answer.status_code, answer.headers.get("ETag"), answer.content) for url, answer in answers.items()}


async def _export(api: ApiClient, record_property: Callable[[str, object], None]) -> _Backup:
    """The backup of the stack: the document, its size recorded, then the archive."""
    sections = [*_OWNER_SECTIONS, _RECORDS, _SETTINGS, _ROUTES]
    exported = await api.request_raw("POST", "/api/backup/export", json={"sections": sections})
    assert exported.status_code == 200, exported.text
    document = exported.json()
    assert document["errors"] == {}, document["errors"]
    record_property(f"backup_document_bytes_with_a_version_of_{len(_MANY)}_files", len(exported.content))
    archive = await api.request_raw("GET", _ARCHIVE_PATH)
    assert archive.status_code == 200, archive.text
    return _Backup(document, archive.content)


async def _import_sections(api: ApiClient, backup: _Backup, *sections: str, mode: str = "skip") -> dict[str, Any]:
    """Import ``sections`` of the document, none refusing anything; each one's report."""
    body = {"document": backup.document, "sections": sections, "mode": mode}
    result = await api.post("/api/backup/import", json=body)
    assert result["ok"], result
    return result["sections"]


async def _import_archive(api: ApiClient, backup: _Backup, *, mode: str) -> None:
    """Import the archive, every entry of it written: ``skip`` is for a stack that holds none of its objects."""
    with tarfile.open(fileobj=io.BytesIO(backup.archive)) as archive:
        entries = len(archive.getnames())
    answer = await api.request_raw(
        "POST",
        f"{_ARCHIVE_PATH}?mode={mode}",
        content=backup.archive,
        headers={"Content-Type": "application/x-tar"},
    )
    assert answer.status_code == 200, answer.text
    assert answer.json()["data"] == {"written": entries, "skipped": 0, "refused": []}


async def _restore_owner(api: ApiClient, backup: _Backup, key_id: str) -> ApiClient:
    """Restore the publications' owner; its client, by the key the restore minted anew."""
    reports = await _import_sections(api, backup, *_OWNER_SECTIONS)
    minted = {key["user_id"]: key["api_key"] for key in reports["access_control"]["details"]["new_api_keys"]}
    return api.with_token(minted[key_id])


def _assert_stands_with_defaults(restored: dict[str, Any], kept: dict[str, Any]) -> None:
    """``restored`` is the publication ``kept`` with its versions, no setting of it and no version under test."""
    assert restored["publication"] == {**kept["publication"], "settings": _DEFAULT_SETTINGS, "test": None}
    of_the_test = {"is_test", "preview_answers", "preview_address"}
    assert [
        {field: value for field, value in version.items() if field not in of_the_test}
        for version in restored["versions"]
    ] == [
        {field: value for field, value in version.items() if field not in of_the_test} for version in kept["versions"]
    ]
    assert not any(version["is_test"] for version in restored["versions"])


async def _publish_anew(stack: TaiStack, owner: ApiClient, published: _Published, *, port: int) -> None:
    """Delete the pages and the app, and publish others under their names: the pages twice, the app once and up."""
    for name in (published.pages, published.app):
        await owner.delete(publication_path(name))
    for url in (published.pages_address, published.pages_preview, published.app_address, published.app_preview):
        assert_page(await visit(stack, url), NOTHING_HERE)

    await publish_upload(owner, published.pages, _page("the first pages made anew"), kind="files")
    await publish_upload(owner, published.pages, _page("the pages made anew"))
    session_id = await opened(owner, published.agent)
    await put_folder(owner, session_id, _APP_FOLDER, _page("the app made anew"))
    await publish_app(owner, published.app, session_id, _APP_FOLDER, port=port, start=_keeping_start(port, "anew"))
    anew = await _served(stack, (published.pages_address, published.app_address))
    assert [content for _status, _tag, content in anew.values()] == [
        _page("the pages made anew")["index.html"],
        _page("the app made anew")["index.html"],
    ]


async def _restore_records(
    stack: TaiStack, owner: ApiClient, backup: _Backup, published: _Published, kept: _Reads, served: _Answers
) -> None:
    """Restore the records and the files alone: each publication stands with the defaults and serves what needs no
    setting; a chat has no target."""
    await _import_sections(stack.api(), backup, _RECORDS)
    await _import_archive(stack.api(), backup, mode="skip")

    assert {row["name"] for row in (await owner.get(PUBLICATIONS_PATH))["items"]} == set(published.names)
    for name, restored in (await _read_all(owner, published.names)).items():
        _assert_stands_with_defaults(restored, kept[name])
    by_the_records = published.served_by_the_records
    assert await _served(stack, by_the_records) == {url: served[url] for url in by_the_records}
    assert_page(await visit(stack, published.chat_address), NOTHING_PUBLISHED)
    many = await visit(stack, published.many_address)
    assert_page(many, files_page(len(_MANY)))
    assert all(f">{path}</a>" in many.text for path in _MANY)


async def _restore_settings(
    stack: TaiStack, owner: ApiClient, backup: _Backup, published: _Published, kept: _Reads, served: _Answers
) -> None:
    """Restore the settings after the records: everything reads and serves as on the first stack."""
    await _import_sections(stack.api(), backup, _SETTINGS, _ROUTES)

    assert await _read_all(owner, published.names) == kept
    assert await _served(stack, published.urls) == served


async def _replace_two(
    stack: TaiStack, owner: ApiClient, published: _Published, kept: _Reads, served: _Answers
) -> None:
    """Delete two publications and publish others under their names: no other publication is touched."""
    port = kept[published.app]["publication"]["live"]["body"]["port"]
    await _publish_anew(stack, owner, published, port=port)

    others, their_addresses = (published.many, published.chat), (published.many_address, published.chat_address)
    assert await _read_all(owner, others) == {name: kept[name] for name in others}
    assert await _served(stack, their_addresses) == {url: served[url] for url in their_addresses}


async def _restore_over(
    stack: TaiStack, owner: ApiClient, backup: _Backup, published: _Published, kept: _Reads, served: _Answers
) -> None:
    """Restore over the two made anew: each archived live version is live under the next free number, and the app comes
    up on it in the sandbox it had, where a file outside its version's folder stands."""
    await _import_sections(stack.api(), backup, _RECORDS, _SETTINGS, mode="overwrite")
    await _import_archive(stack.api(), backup, mode="overwrite")

    for name, number in ((published.pages, 4), (published.app, 3)):
        restored, archived = (await _read(owner, name))["publication"], kept[name]["publication"]
        assert restored == {**archived, "live": {**archived["live"], "version": number}}
    assert await _served(stack, published.urls) == served
    starts = await visit(stack, f"{published.app_address}/data/starts")
    assert (starts.status_code, starts.content) == (200, b"anew\narchived\n")


@pytest.mark.timeout(300)
async def test_the_document_and_the_archive_restore_the_publications_on_a_fresh_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
    app_port: Callable[[], int],
    uniq: Callable[[str], str],
    record_property: Callable[[str, object], None],
) -> None:
    booted = functools.partial(
        boot_seeded_stack,
        infra,
        builder=build_bridge_publishing_stack,
        seed=functools.partial(seed_bridge_authz, infra),
        resource_kwargs={
            "twilio_api_base_url": fake_twilio.api_base_url,
            "whatsapp_api_base_url": fake_whatsapp.api_base_url,
            **connector_keys(),
        },
    )
    with booted(tmp_path_factory.mktemp("source")) as (source, _root_token):
        api = source.api()
        owner_id, _display_name = await create_principal(api, uniq, kind="human")
        key_id, token = await mint_key_for(api, uniq, owner_id)
        await grant_not_live(api, owner_id)
        owner = api.with_token(token)
        published = await _publish_all(owner, key_id, uniq, app_port)
        kept = await _read_all(owner, published.names)
        served = await _served(source, published.urls)
        backup = await _export(api, record_property)

    assert {status for status, _tag, _content in served.values()} == {200}, served
    app = kept[published.app]
    assert (app["publication"]["live"]["version"], app["publication"]["test"]["version"]) == (1, 2), app

    with booted(tmp_path_factory.mktemp("target")) as (target, _root_token):
        owner = await _restore_owner(target.api(), backup, key_id)
        await _restore_records(target, owner, backup, published, kept, served)
        await _restore_settings(target, owner, backup, published, kept, served)
        await _replace_two(target, owner, published, kept, served)
        await _restore_over(target, owner, backup, published, kept, served)
