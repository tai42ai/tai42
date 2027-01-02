"""Tool-edge authorization — one decision for the MCP surface and background executions.

The decision is consumed at the shared tool-dispatch seam, by every door's call. The
``access_control/`` primitives are the single implementation of the permission decision; this
package is their SECOND consumer (the HTTP middleware is the first).
:func:`~tai42_skeleton.authz.check.check` is the one entry point.

Every run consumes the same decision without a token: its door binds the identity it
acts as into the dedicated ``execution_identity`` contextvar, and the shared
tool-dispatch seam authorizes each call against it. That surface is on
``authz.execution`` / ``authz.execution_identity``:
``execution_identity_scope`` is the set/reset every door's bind goes through, and
keeping it beside the contextvar's set/reset trio it wraps is what makes the
paired-``finally`` discipline the path of least resistance, mirroring how
``access_control`` keeps its request-scope setters on their own module.

The decision and its ``synthesize_path`` helper are on ``authz.check``, the identity types on
``authz.identity``, the refusals of a bound identity on ``authz.refusals``, the request
caller's decision on ``authz.caller``, the fire-time binding on ``authz.execution`` /
``authz.execution_identity`` (above), and on ``authz.resolver`` the name→operation
resolution both edges run before the decision, and the retriable refusal it raises while
the operation surface is mid-rebuild.
"""
