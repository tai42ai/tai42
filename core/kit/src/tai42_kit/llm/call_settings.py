"""The settings a call's model is built from: the deployment's, with the call's own over them.

A call that names its own address is sent to a server the caller chose, so no key of the deployment goes
with it: not the deployment's configured key, and not the provider's key variable in the host's
environment, which the provider's client reads when it is handed no key. Such a call carries its own key,
or :data:`NO_KEY` in its place.
"""

from collections.abc import Mapping
from typing import Any

from tai42_kit.llm._carry import ConnectionNames
from tai42_kit.llm.classifier import classifier_connection_names
from tai42_kit.llm.embedding import embedding_connection_names
from tai42_kit.llm.models import chat_connection_names
from tai42_kit.llm.settings import ClassifierSettings, EmbeddingSettings, LLMSettings

# Sent as the key of a call that names an address and no key; a key-less server ignores it.
NO_KEY = "no-key"

type DeploymentSettings = LLMSettings | EmbeddingSettings | ClassifierSettings


def settings_for_call(provider: str, deployment: DeploymentSettings, given: Mapping[str, Any]) -> dict[str, Any]:
    """``given`` merged over ``deployment``'s settings, for a model of ``provider``.

    Where ``given`` names an address, under any name the provider's build takes one by, the deployment's
    address and key are left out, and a call that names no key (in any form the build takes one) gets
    :data:`NO_KEY`. A call that names no address takes every deployment setting it does not set.
    """
    merged = deployment.with_fallbacks(dict(given))
    if not given:
        return merged
    names = _connection_names(provider, deployment)
    if names.address.isdisjoint(given):
        return merged
    connection = names.address | names.key
    merged = {name: value for name, value in merged.items() if name in given or name not in connection}
    if names.key.isdisjoint(given) and not names.key_elsewhere(given):
        merged["api_key"] = NO_KEY
    return merged


def _connection_names(provider: str, deployment: DeploymentSettings) -> ConnectionNames:
    match deployment:
        case LLMSettings():
            return chat_connection_names(provider)
        case EmbeddingSettings():
            return embedding_connection_names(provider)
        case ClassifierSettings():
            return classifier_connection_names(provider)
