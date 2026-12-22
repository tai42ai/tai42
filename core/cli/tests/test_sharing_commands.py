"""The share and unshare verbs of every owned kind's noun, against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from typing import cast

import click
import httpx
import pytest

from tai42_cli import app as app_module

from .remote_harness import data_response, run_cli

_VERBS = [
    (["hooks", "share", "h1"], ["hooks", "unshare", "h1"], "/api/hooks/h1"),
    (
        ["hooks", "share-trigger-link", "l1"],
        ["hooks", "unshare-trigger-link", "l1"],
        "/api/hooks/trigger-links/l1",
    ),
    (["schedules", "share", "nightly"], ["schedules", "unshare", "nightly"], "/api/schedules/nightly"),
    (["conversations", "share", "chat"], ["conversations", "unshare", "chat"], "/api/conversations/chat"),
    (["presets", "share", "summarize"], ["presets", "unshare", "summarize"], "/api/presets/summarize"),
    (
        ["storage", "share", "docs/report.pdf"],
        ["storage", "unshare", "docs/report.pdf"],
        "/api/storage/resources/docs/report.pdf",
    ),
]


@pytest.mark.parametrize(("share", "unshare", "path"), _VERBS)
def test_share_posts_the_principals_named_and_unshare_posts_no_body(
    monkeypatch: pytest.MonkeyPatch, share: list[str], unshare: list[str], path: str
) -> None:
    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        return data_response({"name": "x", "visibility": "shared", "shared_with": ["alice", "bob"]})

    assert run_cli(monkeypatch, handler, [*share, "--with", "alice", "--with", "bob"]).exit_code == 0
    assert run_cli(monkeypatch, handler, unshare).exit_code == 0
    (share_method, share_path, share_body), (unshare_method, unshare_path, unshare_body) = seen
    assert (share_method, share_path, json.loads(share_body)) == ("POST", f"{path}/share", {"with": ["alice", "bob"]})
    assert (unshare_method, unshare_path, unshare_body) == ("POST", f"{path}/unshare", b"")


def test_everyone_shares_with_the_whole_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return data_response({"name": "h1", "visibility": "shared", "shared_with": "*"})

    assert run_cli(monkeypatch, handler, ["hooks", "share", "h1", "--everyone"]).exit_code == 0
    assert bodies == [{"with": "*"}]


@pytest.mark.parametrize("extra", [[], ["--with", "alice", "--everyone"]])
def test_share_takes_principals_or_everyone_and_not_both_nor_neither(
    monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a refused share sends nothing")

    result = run_cli(monkeypatch, handler, ["hooks", "share", "h1", *extra])
    assert result.exit_code != 0
    assert "--everyone" in result.output


@pytest.mark.parametrize(
    ("group", "share", "unshare", "record"),
    [
        ("agents", "share", "unshare", "an agent"),
        ("hooks", "share", "unshare", "a hook"),
        ("hooks", "share-trigger-link", "unshare-trigger-link", "a trigger link"),
        ("schedules", "share", "unshare", "a schedule"),
        ("conversations", "share", "unshare", "a conversation route"),
        ("presets", "share", "unshare", "a preset"),
        ("storage", "share", "unshare", "a stored file"),
    ],
)
def test_share_and_unshare_help_names_the_record_with_its_article(
    group: str, share: str, unshare: str, record: str
) -> None:
    noun = cast(click.Group, app_module.app.commands[group])
    assert (noun.commands[share].help or "").split("\n\n")[0] == (
        f"Share {record} with everyone or with named principals."
    )
    assert (noun.commands[unshare].help or "").split("\n\n")[0] == f"Stop sharing {record}."
