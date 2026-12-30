"""A session's network tier: what a null network opens on, and the refusal in the asker's and the person's words."""

from __future__ import annotations

import pytest
from tai42_contract.sandbox.models import SandboxNetwork

from tai42_skeleton.sessions.network_tier import network_refusal, opened_network

pytestmark = pytest.mark.usefixtures("process_app_with_empty_manifest")


def _ceiling(monkeypatch: pytest.MonkeyPatch, network: SandboxNetwork) -> None:
    monkeypatch.setenv("TAI_MCP_SANDBOX_EGRESS", network)


@pytest.mark.parametrize(
    ("asker", "person", "text"),
    [
        (
            "agent assistant",
            "your",
            "your network reach is platform tools only; agent assistant asks for network internal",
        ),
        (
            "connector Acme",
            "Alice's",
            "Alice's network reach is platform tools only; connector Acme asks for network internal",
        ),
    ],
)
def test_a_network_beyond_the_reach_is_refused_in_the_words_given(
    monkeypatch: pytest.MonkeyPatch, asker: str, person: str, text: str
) -> None:
    _ceiling(monkeypatch, "egress")
    assert network_refusal("internal", "tools-only", asker=asker, person=person) == text


@pytest.mark.parametrize("reach", ["open", "tools-only"])
def test_a_network_above_the_ceiling_is_refused_by_the_ceiling_whatever_the_reach(
    monkeypatch: pytest.MonkeyPatch, reach: str
) -> None:
    _ceiling(monkeypatch, "internal")
    refusal = network_refusal("egress", reach, asker="connector Acme", person="Alice's")
    assert refusal == "network egress is above the deployment ceiling internal"


@pytest.mark.parametrize(("network", "reach"), [("none", "tools-only"), ("internal", "open"), ("egress", "open")])
def test_a_network_within_the_reach_and_the_ceiling_is_not_refused(
    monkeypatch: pytest.MonkeyPatch, network: SandboxNetwork, reach: str
) -> None:
    _ceiling(monkeypatch, "egress")
    assert network_refusal(network, reach, asker="agent assistant", person="your") is None


@pytest.mark.parametrize(
    ("network", "reach", "opened"),
    [
        (None, "open", "internal"),
        (None, "tools-only", "none"),
        ("none", "open", "none"),
        ("egress", "tools-only", "egress"),
    ],
)
def test_a_null_network_opens_on_the_most_the_reach_allows_and_a_set_one_on_itself(
    monkeypatch: pytest.MonkeyPatch, network: SandboxNetwork | None, reach: str, opened: SandboxNetwork
) -> None:
    _ceiling(monkeypatch, "internal")
    assert opened_network(network, reach) == opened
