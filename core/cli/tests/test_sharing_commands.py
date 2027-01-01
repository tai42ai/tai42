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
    (
        ["sandbox", "profiles", "share", "small"],
        ["sandbox", "profiles", "unshare", "small"],
        "/api/sandbox/profiles/small",
    ),
    (["publications", "share", "docs"], ["publications", "unshare", "docs"], "/api/publications/docs"),
    (["variables", "share", "REPORT_TOKEN"], ["variables", "unshare", "REPORT_TOKEN"], "/api/variables/REPORT_TOKEN"),
    (["states", "share", "status"], ["states", "unshare", "status"], "/api/states/status"),
    (
        ["state-templates", "share", "counters"],
        ["state-templates", "unshare", "counters"],
        "/api/state-templates/counters",
    ),
    (
        ["jq-library", "share", "util/strings.jq"],
        ["jq-library", "unshare", "util/strings.jq"],
        "/api/jq-library/files/util/strings.jq",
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


@pytest.mark.parametrize("extra", [[], ["--everyone"], ["--with", "alice", "--everyone"]])
def test_share_takes_named_principals_alone(monkeypatch: pytest.MonkeyPatch, extra: list[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a refused share sends nothing")

    assert run_cli(monkeypatch, handler, ["hooks", "share", "h1", *extra]).exit_code == 2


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
        ("publications", "share", "unshare", "a publication"),
        ("sandbox profiles", "share", "unshare", "a sandbox profile"),
        ("variables", "share", "unshare", "a variable"),
        ("states", "share", "unshare", "a state"),
        ("state-templates", "share", "unshare", "a state template"),
        ("jq-library", "share", "unshare", "a jq library file"),
    ],
)
def test_share_and_unshare_help_names_the_record_with_its_article(
    group: str, share: str, unshare: str, record: str
) -> None:
    noun = app_module.app
    for part in group.split():
        noun = cast(click.Group, noun.commands[part])
    assert (noun.commands[share].help or "").split("\n\n")[0] == f"Share {record} with named principals."
    assert (noun.commands[unshare].help or "").split("\n\n")[0] == f"Stop sharing {record}."
