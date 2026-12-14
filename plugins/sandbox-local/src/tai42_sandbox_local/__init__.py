"""Direct/host sandbox provider for the TAI ecosystem.

The provider is :mod:`tai42_sandbox_local.provider`: the host names that module in its manifest's
``sandbox_module`` field, and its import registers the provider on the global ``tai42_app`` handle;
exactly one sandbox provider is active per deployment. The package itself imports nothing, so that
:mod:`tai42_sandbox_local.holder` runs as a process of its own, with no app to register on.
"""
