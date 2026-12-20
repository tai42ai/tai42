"""The settings a call's model is built from: the deployment's, with the call's own over them.

A call that sets its own channel — an address, a proxy, or a transport or HTTP client of its own — is sent to a
server the caller chose, so no key of the deployment goes with it: not the deployment's configured key, and not
the provider's key variable in the host's environment, which the provider's client reads when it is handed no key.
Such a call carries its own key, or :data:`NO_KEY` in its place.
"""

from collections.abc import Mapping
from typing import Any

from tai42_kit.llm._carry import is_blank
from tai42_kit.llm._provider_build import Connection
from tai42_kit.llm.classifier import classifier_build
from tai42_kit.llm.embedding import embedding_build
from tai42_kit.llm.models import chat_build
from tai42_kit.llm.settings import ClassifierSettings, EmbeddingSettings, LLMSettings

# Sent as the key of a call that sets its own channel and no key; a key-less server ignores it.
NO_KEY = "no-key"

type DeploymentSettings = LLMSettings | EmbeddingSettings | ClassifierSettings


def settings_for_call(provider: str, deployment: DeploymentSettings, given: Mapping[str, Any]) -> dict[str, Any]:
    """``given`` merged over ``deployment``'s settings, for a model of ``provider``.

    A channel setting or a key given null or empty is not given. Where ``given`` sets a channel setting of the
    provider's build, the deployment's address and key are left out, the provider's check runs over ``given``, and
    a call that names no key (in any form the build takes one) gets :data:`NO_KEY`. A call that sets no channel
    setting takes every deployment setting it does not set.
    """
    if not given:
        return deployment.with_fallbacks({})
    connection = _connection(provider, deployment)
    reached = connection.channel | connection.key
    given = {name: value for name, value in given.items() if name not in reached or not is_blank(value)}
    merged = deployment.with_fallbacks(given)
    if connection.channel.isdisjoint(given):
        return merged
    connection.check(given)
    merged = {name: value for name, value in merged.items() if name in given or name not in reached}
    if connection.key.isdisjoint(given) and not connection.key_elsewhere(given):
        merged["api_key"] = NO_KEY
    return merged


def _connection(provider: str, deployment: DeploymentSettings) -> Connection:
    match deployment:
        case LLMSettings():
            return chat_build(provider).connection()
        case EmbeddingSettings():
            return embedding_build(provider).connection()
        case ClassifierSettings():
            return classifier_build(provider).connection()
