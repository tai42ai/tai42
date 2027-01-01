"""A model call's pause: the index, the hook, the drive's record, the resume, the chain and the takedown.

A pause belongs to a run (the tree the outermost dispatch started, its ``run_delivery_id``) and stands on one step of a
thread; a thread holds the pauses and the recorded ends of many runs over its life; a drive is one attempt at a run's
step. A takedown ends one step of one run. A later call on a thread ends another run's pause, never its own run's,
which it refuses. A drive's raise takes down what the drive left (its questions, the chained calls it claimed, the step
it indexed) only where that raise is or records the run's end; a raise the platform redelivers leaves it standing for
the next drive.

What a drive left is read back from its thread (the markers of the thread's latest step, committed or pending) by
whoever ends the step with the run's failed or aborted end, after that end is recorded, and by the next call on the
thread, after it ends their places. The platform declares to the drive whether it redelivers its end; a drive whose end
nobody redelivers, or that has begun its run, ends the run on every raise but one that leaves the step to its lease
holder, to the run's kill or to the next call on its thread, which ends nothing.
"""
