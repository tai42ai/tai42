"""The turn engine — turns an accepted message into a tool turn or a session's input.

One inbound message (channel door :func:`accept`, a channel's reaction door
:func:`accept_reaction`, authed API door :func:`submit_api_message`, event door
:func:`submit_event`) resolves to its route and runs that route's target under the route's
runs_as key: a TOOL target IN-PROCESS, its produced answer persisted as a durable record the
delivery executor sends back; an AGENT template or a SESSION target as an input of a session,
whose holder answers the address.

A parked tool target resumes out of band and its resuming consumer owns delivery-back, so the
platform binds a generic tool-route completion and ends the turn silently.
"""
