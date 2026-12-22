"""Record a deployment's model calls to files and answer the same calls from them, for tests.

``MODEL_REPLAY_MODE`` (:class:`~tai42_kit.model_replay_settings.ModelReplaySettings`) selects it for the whole
process: ``off`` leaves every model as its vendor built it; ``record`` answers a recorded call from its
file and makes and records any other; ``replay`` answers a recorded call and refuses any other with
:class:`ModelCallNotRecordedError`, so no live call is made. The chat, embedding and classifier
builders apply it where they construct the vendor object, the one point every call passes.

Two calls are the same when the model id, the input, every call keyword and, for embeddings, the
settings that shape the vectors are (:mod:`~tai42_kit.llm.replay._key`). A recording holds the prompt,
the messages and the answer verbatim, so it is as sensitive as the conversation it records.
"""

from tai42_kit.llm.replay._chat import ReplayChatModelMixin, replay_chat_model_class
from tai42_kit.llm.replay._classifier import replayed_classifier
from tai42_kit.llm.replay._embeddings import ReplayEmbeddingsMixin, replay_embeddings_class
from tai42_kit.llm.replay._errors import (
    ModelCallNotRecordedError,
    ModelReplayFormatError,
    ModelReplayKeyError,
    ModelReplayUnsupportedError,
)

__all__ = [
    "ModelCallNotRecordedError",
    "ModelReplayFormatError",
    "ModelReplayKeyError",
    "ModelReplayUnsupportedError",
    "ReplayChatModelMixin",
    "ReplayEmbeddingsMixin",
    "replay_chat_model_class",
    "replay_embeddings_class",
    "replayed_classifier",
]
