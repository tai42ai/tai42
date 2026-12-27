"""Tests for the GitHub webhook-signature verifier and its registration.

The signature vector is GitHub's documented example, pinned and recomputed in-test.
The secret only ever lives in a ``monkeypatch`` env var, never a committed fixture.
``verify`` is async; each test drives it through ``asyncio.run``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.webhooks import SeenSetClaim, WebhookVerificationError

from tai42_webhook_verifier_github.verifier import GitHubWebhookVerifier

# GitHub's documented example vector (Validating deliveries). Example secret only.
_SECRET_ENV = "GITHUB_WEBHOOK_SECRET"
_EXAMPLE_SECRET = "It's a Secret to Everybody"  # GitHub's published example, not a real secret
_EXAMPLE_BODY = b"Hello, World!"
_EXAMPLE_SIGNATURE = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"


def _config() -> dict[str, Any]:
    return {"secret_env": _SECRET_ENV}


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _verify(body: bytes, headers: Mapping[str, str], config: dict[str, Any]) -> None:
    return asyncio.run(GitHubWebhookVerifier().verify(body, headers, config))


@pytest.fixture
def secret_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the shared secret via env, never a committed value."""
    monkeypatch.setenv(_SECRET_ENV, _EXAMPLE_SECRET)


def test_github_example_vector_is_self_consistent() -> None:
    """The pinned vector matches a fresh recompute — deterministic and stable."""
    assert _sign(_EXAMPLE_BODY, _EXAMPLE_SECRET) == _EXAMPLE_SIGNATURE


@pytest.mark.usefixtures("secret_env")
def test_valid_signature_returns_none() -> None:
    headers = {"X-Hub-Signature-256": _EXAMPLE_SIGNATURE}
    assert _verify(_EXAMPLE_BODY, headers, _config()) is None


@pytest.mark.usefixtures("secret_env")
def test_header_lookup_is_case_insensitive() -> None:
    headers = {"x-hub-signature-256": _EXAMPLE_SIGNATURE}
    assert _verify(_EXAMPLE_BODY, headers, _config()) is None


@pytest.mark.usefixtures("secret_env")
def test_tampered_body_fails() -> None:
    headers = {"X-Hub-Signature-256": _EXAMPLE_SIGNATURE}
    with pytest.raises(WebhookVerificationError):
        _verify(_EXAMPLE_BODY + b"!", headers, _config())


@pytest.mark.usefixtures("secret_env")
def test_missing_header_fails() -> None:
    with pytest.raises(WebhookVerificationError):
        _verify(_EXAMPLE_BODY, {}, _config())


@pytest.mark.usefixtures("secret_env")
def test_wrong_prefix_fails() -> None:
    # A correct-length hex digest under the wrong (sha1) algorithm prefix.
    digest = hmac.new(_EXAMPLE_SECRET.encode("utf-8"), _EXAMPLE_BODY, hashlib.sha256).hexdigest()
    headers = {"X-Hub-Signature-256": "sha1=" + digest}
    with pytest.raises(WebhookVerificationError):
        _verify(_EXAMPLE_BODY, headers, _config())


@pytest.mark.usefixtures("secret_env")
def test_truncated_length_fails() -> None:
    # Right prefix, right leading hex, but truncated below 64 chars.
    headers = {"X-Hub-Signature-256": _EXAMPLE_SIGNATURE[:-2]}
    with pytest.raises(WebhookVerificationError):
        _verify(_EXAMPLE_BODY, headers, _config())


@pytest.mark.usefixtures("secret_env")
def test_digest_mismatch_fails() -> None:
    # Well-formed prefix and 64 hex chars, but not the right digest.
    headers = {"X-Hub-Signature-256": "sha256=" + "0" * 64}
    with pytest.raises(WebhookVerificationError):
        _verify(_EXAMPLE_BODY, headers, _config())


@pytest.mark.usefixtures("secret_env")
def test_non_hex_digest_fails() -> None:
    # Right prefix and length, but a non-hex digest — rejected as an ordinary failure.
    headers = {"X-Hub-Signature-256": "sha256=" + "z" * 64}
    with pytest.raises(WebhookVerificationError, match="not valid hex"):
        _verify(_EXAMPLE_BODY, headers, _config())


@pytest.mark.usefixtures("secret_env")
def test_uses_constant_time_compare(monkeypatch: pytest.MonkeyPatch) -> None:
    """The final compare goes through ``hmac.compare_digest`` (constant-time)."""
    import tai42_webhook_verifier_github.verifier as verifier_module

    calls: list[tuple[Any, Any]] = []
    real = hmac.compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return real(a, b)

    # Patch the name the verifier module resolves at call time.
    monkeypatch.setattr(verifier_module.hmac, "compare_digest", spy)

    headers = {"X-Hub-Signature-256": _EXAMPLE_SIGNATURE}
    _verify(_EXAMPLE_BODY, headers, _config())

    assert len(calls) == 1


def test_missing_secret_env_var_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing env var raises loudly (not a WebhookVerificationError) — fails CLOSED."""
    monkeypatch.delenv(_SECRET_ENV, raising=False)
    headers = {"X-Hub-Signature-256": _EXAMPLE_SIGNATURE}
    with pytest.raises(KeyError):
        _verify(_EXAMPLE_BODY, headers, _config())


def test_empty_secret_env_var_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty env var raises loudly — an empty secret keys a forgeable HMAC, so fails CLOSED."""
    monkeypatch.setenv(_SECRET_ENV, "")
    headers = {"X-Hub-Signature-256": _sign(_EXAMPLE_BODY, "")}
    with pytest.raises(ValueError, match="set but empty"):
        _verify(_EXAMPLE_BODY, headers, _config())


def test_replay_defense_keys_on_delivery_id() -> None:
    """The seen-set key is the ``X-GitHub-Delivery`` UUID; default window is a day."""
    defense = GitHubWebhookVerifier().replay_defense(_EXAMPLE_BODY, {"X-GitHub-Delivery": "uuid-1"}, _config())
    assert isinstance(defense, SeenSetClaim)
    assert defense.key == "github:uuid-1"
    assert defense.ttl_seconds == 86400


def test_replay_defense_delivery_header_case_insensitive() -> None:
    defense = GitHubWebhookVerifier().replay_defense(_EXAMPLE_BODY, {"x-github-delivery": "uuid-2"}, _config())
    assert isinstance(defense, SeenSetClaim)
    assert defense.key == "github:uuid-2"


def test_replay_defense_custom_window_honored() -> None:
    defense = GitHubWebhookVerifier().replay_defense(
        _EXAMPLE_BODY, {"X-GitHub-Delivery": "uuid-3"}, {**_config(), "replay_window_seconds": 600}
    )
    assert isinstance(defense, SeenSetClaim)
    assert defense.ttl_seconds == 600


def test_replay_defense_missing_delivery_header_fails_closed() -> None:
    """A validly-signed delivery with no delivery id cannot be deduped — refused, not
    dispatched undefended."""
    with pytest.raises(WebhookVerificationError, match="X-GitHub-Delivery"):
        GitHubWebhookVerifier().replay_defense(_EXAMPLE_BODY, {}, _config())


def _readme_delivery(delivery_id: str) -> tuple[bytes, dict[str, str]]:
    """The body and headers the README's local delivery sends, its ``uuidgen`` answering ``delivery_id``."""
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    section = readme.split("### Simulate a signed delivery locally", 1)[1]
    command = section.split("```bash", 1)[1].split("```", 1)[0]
    body_line = re.search(r"^BODY='(.*)'$", command, re.MULTILINE)
    assert body_line is not None
    body = body_line[1].encode("utf-8")
    values = {"$SIG": _sign(body, _EXAMPLE_SECRET), "$(uuidgen)": delivery_id}
    headers: dict[str, str] = dict(re.findall(r'-H "([^:"]+): ([^"]+)"', command))
    return body, {name: values.get(value, value) for name, value in headers.items()}


@pytest.mark.usefixtures("secret_env")
def test_the_readme_s_local_delivery_is_accepted_under_a_new_id_each_time() -> None:
    keys = []
    for delivery_id in ("uuid-1", "uuid-2"):
        body, headers = _readme_delivery(delivery_id)
        assert _verify(body, headers, _config()) is None
        defense = GitHubWebhookVerifier().replay_defense(body, headers, _config())
        assert isinstance(defense, SeenSetClaim)
        keys.append(defense.key)
    assert keys == ["github:uuid-1", "github:uuid-2"]


@pytest.mark.parametrize("window", [0, -1])
def test_replay_defense_non_positive_window_raises(window: int) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        GitHubWebhookVerifier().replay_defense(
            _EXAMPLE_BODY, {"X-GitHub-Delivery": "u"}, {**_config(), "replay_window_seconds": window}
        )


def test_replay_defense_bool_window_raises() -> None:
    with pytest.raises(ValueError, match="must be an int"):
        GitHubWebhookVerifier().replay_defense(
            _EXAMPLE_BODY, {"X-GitHub-Delivery": "u"}, {**_config(), "replay_window_seconds": True}
        )


@pytest.mark.parametrize("window", [1.5, "5"])
def test_replay_defense_non_int_window_raises(window: Any) -> None:
    # A float or a numeric string is not a sane seconds count: an operator
    # misconfiguration that fails CLOSED, never a coerced window.
    with pytest.raises(ValueError, match="must be an int"):
        GitHubWebhookVerifier().replay_defense(
            _EXAMPLE_BODY, {"X-GitHub-Delivery": "u"}, {**_config(), "replay_window_seconds": window}
        )


def test_is_post_only() -> None:
    """A body-signature verifier is POST-only: a door rejects GET for its topic."""
    assert GitHubWebhookVerifier().post_only is True


def test_registration(load_registrations: Callable[[str], Any]) -> None:
    """Importing the package registers the ``github`` verifier on the handle."""
    app = load_registrations("tai42_webhook_verifier_github")
    assert set(app.webhook_verifiers.registered) == {"github"}
    assert isinstance(app.webhook_verifiers.get("github"), GitHubWebhookVerifier)
