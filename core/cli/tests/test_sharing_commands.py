"""The share and unshare verbs of every owned kind's noun, against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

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
