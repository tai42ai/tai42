# tai42-sandbox-docker

Docker sandbox provider for the TAI ecosystem — per-session containers on a
REMOTE Docker engine over the Docker Engine API.

Each session runs as its own hardened container on a remote engine reached over
mTLS. The app container spawns no local process, holds no host Docker socket, and
mounts no host path; real work is driven through the engine's exec API against an
idle session container.

## Enable it

```yaml manifest.yml
sandbox_module: tai42_sandbox_docker
```

## Session image

A session image must provide `sh`, the `setsid`, `mkfifo`, `mv`, `rm`, `cat`, `dd`, `kill`,
`readlink`, `ls` and `sleep` commands (`sleep` taking a fractional time), `env`, `find` and
`stat` for a directory's listing, and `/proc`. The provider mounts a `tmpfs` of its own at
`/run/tai42` in every session container and keeps its files there, so a command may empty
`/tmp`. It runs every command inside a small shell wrapper that records what the command's
output is connected to, in `/run/tai42/tai-exec.<id>.out`, then starts the command in a
process group of its own and writes its process id to a file in `/run/tai42`; a
wrapper that cannot record the output's connection, or cannot create the small pipe file it
holds the command's group with, runs nothing and ends the exec with exit code 126 and a
line on its stderr. The wrapper keeps a small shell process in the command's group until
the wrapper ends, so the group keeps its id after the command itself has exited, and a stop
never signals a group id the container has since given to other processes. Stopping a
running command (on a kill, a timeout, a one-shot call that fails or is cancelled or whose
output passes the exec output bound, or an interactive start that fails or is cancelled
while it attaches) reads the process-id file
and kills the command's process group: the command stops, and so does every process it
started that is still in its group, even when the command itself has already exited. A
process the command started that left its group is never stopped. The stop then looks
through `/proc` for any process that still holds the command's output, as such a process
may, and fails when it cannot read the open files of a process that could. The stop reports
what it found as a line of its own output, so the report reaches the provider as soon as it
is known, before the engine has recorded the stop's own exit. The wrapper survives the
kill, reaps the command and records its status at once, and a stop that killed the
command's group reports that status: a `kill()` ends the output with 137 for the command it
killed, or with the command's own exit code when it had exited before the kill landed, even
while a process the command started still holds its output. A stop whose command's status
does not come within 2 seconds of its kill, as when the wrapper was itself stopped or
killed, fails, since that status cannot be known. A command is running while its own
process runs or a process it started still holds its output. Once the command's own process
has exited, the wrapper waits while any process still holds the output, or while it cannot
read the open files of a process that could, then removes the process-id file and
`/run/tai42/tai-exec.<id>.out` and ends with the command's exit code; a stop while it waits kills
every process still in the command's group, as the command's timeout does, and reports
whether the output is still held. The start of any later exec in the session removes each
such file left in `/run/tai42` that nothing holds any more, as one left by a wrapper that was
itself killed; a later exec that cannot read or remove one fails with exit code 126 and a
line on its stderr, before its command starts. A stop that finds nothing to stop, as after
the wrapper has ended, or whose command the engine never started, leaves a small marker
file in `/run/tai42`, and so, rarely, does one that lands just as the wrapper ends. The session
container runs the engine's init as its main process, which reaps the small shell process
the wrapper keeps in each command's group and every process a command started that outlives
it. That kill has a fixed time limit of 5 seconds, and a further cancellation of the call
does not cut it short. A kill that does not finish in time fails with its time limit, noted
with what the stop had reported before then: its own error line, or the part of it that
arrived, or the engine's refusal of the stop. After a `kill()`, the output still gives
every chunk the provider had received before the kill, read or not, in order, before it
ends.

A command that ended within its timeout, nothing holding its output, is read to the end of
its output however late or slowly that is read, within the Docker engine's own limit: the
engine force-closes the output stream of a command about 2 s after the command exits, so a
command that ended within its timeout with more than roughly 1 MiB of output still pending
in the engine loses that output when its reader pauses for more than 2 s, and the plugin
cannot see that loss. A command whose own process ended within its timeout while a process
it started still holds its output is read to the end of that process's output too, within
the same limit from the moment nothing holds it. While such a reader stays paused, the
engine also holds the end of every other command's output in the same session, and their
exit codes, until that reader reads on or its output is closed: another command that ends
meanwhile ends its output with `SandboxError` once its own grace or its kill's time limit
has passed, and a `kill()` of such a command returns, since the stop's report does not
wait on the engine. Either command is read up to the exec output bound
(`TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES`, default 1 MiB, stdout and stderr counted together).
A one-shot exec whose output passes the bound is stopped as at its timeout, and its result
keeps the output up to the bound, is marked `output_truncated` with the bytes dropped
counted, and carries the command's exit code, or the one the stop read where the command's
own did not arrive; when neither is known the call raises `SandboxError`. An interactive
exec whose output passes the bound is ended by a `kill()`, its output cut at the bound and
its exit marked `output_truncated` the same way. A timeout counts from the moment the command
is asked for, so an engine that never answers the request ends in it too. An interactive exec
started with no timeout is under neither the timeout nor the output bound: it runs until it
exits, a `kill()` ends it or its session's container goes. A command still running at its
timeout raises `SandboxExecTimeoutError` there, whether its output is read or not and however
slowly: its output is cut there. When its output ends with the timeout's stop, the timeout
counts every byte of output the command gave, the output still on its way at the timeout
included; an output that has not ended within 4 s of the stop is noted on the timeout as a
count that may miss output. When a process the command started still holds the output
after the stop, so that it may still be running and writing, the timeout counts the output
received up to the stop, and the stop is logged and noted on the timeout. A timeout still
raises `SandboxExecTimeoutError`, and the other calls still raise their own error, when
that kill fails or does not finish in time: the kill is logged and noted on the error
raised, and so is a kill after which a process the command started still holds its output.
A `kill()` that fails or does not finish in time raises `SandboxError`; one whose
container is gone, as after the session's `destroy()`, or has stopped returns, since the
command ended with it, while one in a paused container raises. A `kill()` after which a
process the command started still holds its output ends the output at once: with the status
the stop reported when it killed the command's group, and with a `SandboxError` when it
found nothing left to kill, as after the wrapper was itself killed, since that command's
status cannot be known: the stop read none, and the engine records no exit code for a
command while a process it started holds its output. After a `kill()` that
finds nothing running and nothing holding the output, the output keeps the command's own
exit code when its stream ends within a short, fixed grace, and reports a `SandboxError`
when it does not; until then the command's stdin still takes writes and the end of input.
An output whose stream ends before the command's exit status is known raises
`SandboxError`, and the command's stdin then takes no more writes; the command may still
be running, and a `kill()` still stops it. Reading the output of a command whose container
is gone raises `SandboxError`. An image without a shell cannot run any command.

A persistent session's image must also provide the `head` command, and its user must be able
to write to `/workspace` and to the spec's `home_path`: the create writes a marker file into
both disks. The engine gives a new volume the owner of the image's own directory at that path,
and root where the image has none there.

## Configuration

The `SANDBOX_DOCKER_` env group. `SANDBOX_DOCKER_HOST` is required (a
`unix:///var/run/...` socket path, a bare socket path, or a `tcp://host:port` (also
written `http://` or `https://`), a network host naming no port dialled on the
engine's 2376 when dialled over TLS (under mTLS, or an `https://` host) and 2375 when
dialled plain; any other form is refused). The mTLS client certificates are read
from files, by default on the canonical `/certs/client` mount
(`SANDBOX_DOCKER_TLS_CERT_PATH`, `SANDBOX_DOCKER_TLS_KEY_PATH` and
`SANDBOX_DOCKER_TLS_CA_PATH`, defaulting to `/certs/client/cert.pem`, `key.pem` and
`ca.pem`); the environment carries only those file paths, never the certificate or key
material. `SANDBOX_DOCKER_NETFILTER_IMAGE` is required too: the image, pinned by digest, of
the one-shot container that programs the engine's packet filter, the engine's own image,
which must carry `ebtables-nft` beside `iptables` and `ip6tables` (the
`docker:<version>-dind` images do). Resource-cap fallbacks (`SANDBOX_DOCKER_DEFAULT_CPU` /
`SANDBOX_DOCKER_DEFAULT_MEMORY_MB`), sent only where the engine holds the cap and refused
where it does not, the image `SANDBOX_DOCKER_PULL_POLICY`, and the shared reap interval
(`SANDBOX_DOCKER_REAP_INTERVAL_SECONDS`) round out the group.

## Prepared environment

A definition naming an `image` is that image as it is. One naming a `base_image` and packages is
built once on the engine, on the `tai-sbx-egress` network under the filter, as root, into the
image `tai-env:<the definition's digest>`: `apt-get update` and `apt-get install` for the `apt`
packages, the `pip` packages in `/opt/tai-env/venv`, the `npm` packages under `/opt/tai-env/node`,
then the base image's own user again. The installs run under root's own `pip` and `npm`
configuration in the base image (its files and `ENV`), so its package index, proxy and certificates
reach them; the packages land under `/opt/tai-env` whatever its `user`, `prefix`, `target` or
`bin-links` say, while a `root` or `python` it sets moves them as it moves every other install
there. `python3` with its `venv` module, where the definition names `pip` packages, and `npm`
with the `node` it runs on, where it names `npm` packages, come from the base image or from the
definition's own `apt` packages, which install first. The base image carries `apt-get` where the
definition names `apt` packages, with `env`, the program those steps set their own variables
through, where it names `pip` or `apt` packages. The tag present is the
cache's hit; a failed build raises with its last output lines.

## Security model

- Remote engine over mTLS — no host Docker socket, no privilege in the app
  container.
- Per-session containers hardened with `no-new-privileges`, all capabilities
  dropped, never privileged, and no host bind mount.
- Own-volumes isolation invariant: a session mounts ONLY its own workspace and home
  volumes and can never read the engine's mTLS client identity.
- Three tier networks the provider creates on the engine, `tai-sbx-none`, `tai-sbx-internal`
  and `tai-sbx-egress` (bridges `tai-sbx-none0`, `tai-sbx-int0`, `tai-sbx-egr0`); a session
  joins its tier's alone and resolves through the engine's embedded resolver.
- The provider's own packet filter, programmed by the netfilter helper (a one-shot container of
  `SANDBOX_DOCKER_NETFILTER_IMAGE` on the daemon's network namespace): one chain of the bridge
  family, below, and two chains per tier,
  reached by the tier's bridge, one from `DOCKER-USER` for what a session sends through the
  engine host and one from `INPUT` for what it sends to the engine host's own addresses. The
  chain `INPUT` jumps to only refuses: what the tier reaches goes on to the engine host's own rules. Every tier reaches
  the engine's resolvers and the engine hosts; `none` nothing more; `internal` the networks `TAI_SANDBOX_INTERNAL_CIDRS`
  names; `egress` no private range (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`,
  `169.254.0.0/16`, `100.64.0.0/10`, `fc00::/7`, `fe80::/10`) and the public internet, or only
  `TAI_SANDBOX_EGRESS_ALLOW`'s addresses. A reload rewrites the chains in one transaction per
  address family and reaches running sessions at once; a reload whose helper run fails ends every
  running session.
- No tier reaches another session: the first rules of every tier's `DOCKER-USER` chain drop what
  leaves by any tier bridge, and the chain `TAI-SBX-BRIDGES` of the bridge family's filter table
  drops every frame a tier bridge forwards from one session to another.
- A session's own way hosts are accepted in the chains `TAI-SBX-OWN` and `TAI-SBX-OWN-IN`, one
  of each path, by its container's MAC address, written before the container starts and removed once it is gone.
- The filter is installed at registration, at every reload, and again by the next create or
  environment build after the engine restarts. Each create, wake and build first asks the engine,
  with one run of the helper, whether the filter stands; the end of the engine's event stream tells
  of a restart too. Nothing runs on an engine whose filter is not installed.
- Under open egress, data a session produces can leave for the public internet;
  `TAI_SANDBOX_EGRESS_ALLOW` narrows it.

## Disks, sleep and wake

An ephemeral session's workspace is an anonymous volume that goes with its container, its home
the image's own directory at the spec's `home_path`, if it has one. A persistent session binds
two named volumes, `tai-sbx.<workspace_key>.workspace` at `/workspace` and
`tai-sbx.<workspace_key>.home` at the spec's `home_path` (any path but `/workspace`), each marked
with the session's key at its first create. A sleep removes the container and keeps both; a wake
runs a new container of the wake's spec over them once both markers read the key, and is refused
`workspace lost: no marker` or `workspace lost: marker of <key>` (the home's the same) otherwise.
An explicit teardown removes both, unforced. After an engine restart, the recovery removes the
stopped containers, sleeps the persistent rows and removes the ephemeral ones; a container the
engine refuses to delete is reported once every other case is settled, and tried again by the
next recovery.

The durable store is provisioned by the deployment that runs the engine.

## Credential channels

The environment a session is created with is held in one file in the container's `/run/tai42`,
a `tmpfs` the provider mounts; the container's user alone reads it and it goes with the
container; an exec's own environment
travels at the front of its stdin. Neither is in any description of the container or an exec,
nor on any command line. `HOME` is the spec's `home_path` unless that environment names another.

See `docs/index.mdx` and the tai-docs operate page for the full settings table and
deployment topology.
