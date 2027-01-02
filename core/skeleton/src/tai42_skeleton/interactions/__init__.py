"""Interactions feature — the ``ask`` core capability.

``ask`` (in ``helper``) is the engine-agnostic author surface satisfying the
``tai42_contract.interactions.Ask`` protocol; the request/response/state models
and the ``AnswerFormat`` enum are the contract's; ``store`` holds
the Redis key shapes + operations shared with the API; ``settings`` the
``INTERACTIONS_*`` config.
"""
