"""The Redis checkpoint saver version the kit's codec and sweep were proven on."""

from importlib.metadata import version


def test_the_redis_saver_is_the_proven_version():
    assert version("langgraph-checkpoint-redis") == "0.5.2", (
        "re-run the checkpoint codec round trip, the adelete_thread cap check and the metadata-merge check, look for a "
        "new method that takes or returns a thread's name (the kit's saver encodes it at every one) and for a search "
        "that does not go through AsyncSearchIndex.search (the kit's index reads whether the answer is whole there), "
        "before moving the Redis saver pin"
    )
