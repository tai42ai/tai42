"""The completions a principal's landed change may still owe, one error each.

Each error names the principal, the change that landed — ``created with the role
<name>``, ``disabled``, ``enabled``, ``removed`` or ``given the role <name>`` with what else the
request held —, what is owed and its cause.
"""

from __future__ import annotations

from tai42_contract.errors import CompletionOwedError


class EnforcementNotRefreshedError(CompletionOwedError):
    """A principal's change that landed whose policy-version bump, its enforcement refresh, failed.

    The enforcement caches follow at their lifetime or the next policy-version bump. A policy
    change's version-history write, which follows the bump, did not run: the history lacks the
    change until the principal's policy is written again. A removal writes no history; its owned
    keys' revocation, which follows the bump, did not run.
    """

    def __init__(self, principal: str, change: str, cause: BaseException) -> None:
        """Report ``principal`` ``change``, its enforcement not refreshed for ``cause``."""
        super().__init__(f"principal {principal} was {change}", "its enforcement is not yet refreshed", cause)


class PolicyHistoryNotWrittenError(CompletionOwedError):
    """A principal's policy change that landed and whose enforcement was refreshed, whose version-history write failed.

    Enforcement holds the change; the policy's version history, its rollback source and audit trail,
    lacks it until the principal's policy is written again.
    """

    def __init__(self, principal: str, change: str, cause: BaseException) -> None:
        """Report ``principal`` ``change``, its policy's version history not written for ``cause``."""
        super().__init__(
            f"principal {principal} was {change}", "its policy's version history is not yet written", cause
        )


class OwnedKeysNotRevokedError(CompletionOwedError):
    """A principal's removal that landed and whose enforcement was refreshed, whose owned api keys were not all revoked.

    Every key of a principal with no policy is refused at the gate; a key's records left behind are
    the residue a revoke of that key clears. A principal created under the same id owns none of them.
    """

    def __init__(self, principal: str, cause: BaseException) -> None:
        """Report ``principal`` removed, its owned keys not all revoked for ``cause``."""
        super().__init__(f"principal {principal} was removed", "its owned keys are not all revoked", cause)
