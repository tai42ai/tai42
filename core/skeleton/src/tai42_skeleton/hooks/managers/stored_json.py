"""A hook and a topic's webhook verifier as stored JSON.

One that cannot be stored and read back raises :class:`~tai42_skeleton.utils.finite_json.UnstorableJsonError`:
every hooks store takes a new one through here, the in-memory one for the refusal alone.
"""

from tai42_contract.hooks.models import HookParams, TopicVerifierBinding

from tai42_skeleton.utils.finite_json import readable_model_json


def hook_json(params: HookParams) -> str:
    """The hook ``params`` as its stored JSON."""
    return readable_model_json(params, f"the hook {params.name!r}")


def topic_verifier_json(topic: str, binding: TopicVerifierBinding) -> str:
    """The webhook verifier ``binding`` of ``topic`` as its stored JSON."""
    return readable_model_json(binding, f"the webhook verifier of topic {topic!r}")
