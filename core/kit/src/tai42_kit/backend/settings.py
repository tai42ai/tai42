"""The settings an execution backend dispatches tools by, and the one of them the host shares."""

from typing import ClassVar

from pydantic import Field

from tai42_kit.settings import TaiBaseSettings


class BackendManifestSettings(TaiBaseSettings):
    """The env key the resolved manifest is exported under: the one value the host and a backend share.

    Mixed into each side's own env group rather than shared as one group, so the
    NAME, DEFAULT and RELOAD CLASS are declared once while each side keeps
    its own ``env_prefix`` (``model_config`` merges down the MRO, so the
    subclass's prefix wins).

    It pins wiring built at boot — a forked child reads the env key it was given — so a
    change converges through a process recycle, not an in-process flip.
    """

    # Abstract group — its field names are unprefixed and it claims no env of its
    # own; excluded from the settings registry. Own-attribute flag, so the
    # concrete per-side subclasses still register.
    registry_exclude: ClassVar[bool] = True

    manifest_key: str = Field(
        default="MANIFEST_KEY",
        json_schema_extra={"reload": "recycle"},
        description=(
            "Environment variable name the resolved tool manifest is passed to a worker under; the host and every "
            "execution backend must use the same name."
        ),
    )


class BackendDispatchSettings(BackendManifestSettings):
    """The fields every execution backend dispatches tools by, mixed into its own env group.

    Beside the ``manifest_key`` the host shares, they are the backend's alone: the dispatch job
    budget, and the kwarg name carrying the target tool name into a queued job.

    ``tool_name_arg`` pins wiring built at boot — a queued job carries the kwarg name the
    producer used — so a change converges through a process recycle, not an in-process flip.
    """

    # Abstract like its base; the flag is each class's own.
    registry_exclude: ClassVar[bool] = True

    task_timeout: int = Field(
        default=300,
        gt=0,
        description=(
            "The dispatch's job budget in seconds: the longest a dispatched job may run on the worker, "
            "and how long a synchronous dispatch waits for its result. The job is cut 3 seconds before it (at half "
            "of a budget under 6 seconds), so its own failure handling runs inside the budget. Worker-side limits "
            "are bound when the worker starts, so a change converges through a process recycle."
        ),
        json_schema_extra={"reload": "recycle"},
    )
    tool_name_arg: str = Field(
        default="backend_tool_name",
        json_schema_extra={"reload": "recycle"},
        description=(
            "Name of the job argument that carries the target tool's name into a queued job; every process that "
            "queues or runs the backend's jobs must use the same name."
        ),
    )
