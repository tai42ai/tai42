# AGENTS.md

Contributor and agent rules for this repository. Terse by design.

This is one uv workspace: `core/*` (contract, kit, cli, skeleton), `plugins/*`, and
`e2e`. Workspace siblings resolve in-tree — never from the index. `e2e/playwright-target`
is an npm package, in the pnpm workspace `e2e/` with the browser suite `e2e/ui`;
`pnpm test` in its directory runs its tests.

## Commits

Conventional Commits, scoped by package directory. The type sets the release:

| Type                                                                 | Release |
| -------------------------------------------------------------------- | ------- |
| `fix:`                                                               | patch   |
| `feat:`                                                              | minor   |
| `feat!:` or a `BREAKING CHANGE:` footer                              | major   |
| `chore:` `docs:` `test:` `ci:` `refactor:` `perf:` `build:` `style:` | none    |

release-please runs in manifest mode: it parses merged commits, raises one
release PR, and on merge tags each changed package `tai42-<name>-v<version>` and
publishes it. A package's `tests/` and `examples/` never enter its published
artifact, so a change under them alone attributes no release to it
(`exclude-paths` in `release-please-config.json`). Non-conforming commits and PR titles fail the `commitlint` check,
as does a `<` that opens markup (followed by a letter, `/`, `!` or `?`) in a
commit header, a `BREAKING CHANGE:` footer or the PR title: the release notes
are parsed as HTML, so write placeholders without angle brackets.

## Build, test, lint

```sh
uv sync --locked --package <package> <the row's flags, if it has any>
uv run --package <package> ruff check .
uv run --package <package> ruff format --check .
uv run --package <package> pyright
uv run --package <package> pytest --cov --cov-report=term-missing
```

The row is the package's in the member table of `.github/workflows/ci.yml`; its
`sync_extra` column holds the flags, extras and groups.

Run each package's checks with its own directory as cwd so its coverage floor,
`filterwarnings`, markers, ruff, and pyright configs bind. `ruff` and `pyright`
from the repository root read the root's own files alone (`scripts`, `tests`,
`conftest.py`); `scripts/pyright-all.sh` sweeps every member as CI does.

Every lint CI runs, from the repository root, with a checkout of
`tai42ai/tai42-lint` at the tag `ci.yml` names as `<lint>`:

```sh
# one package after its sync above, or the root, `.`, after `uv sync --locked`
python3 <lint>/scripts/lint.py --check false --run python --directory <dir>
# a folder with a lock file of npm or pnpm, after `npm ci` or `pnpm install --frozen-lockfile` in it
python3 <lint>/scripts/lint.py --check false --run typescript --directory <dir>
# circular imports and repeated code, over the whole repository
python3 <lint>/scripts/lint.py --check false --run repo --directory .
```

Unused Python code and the layers are scanned at the root alone. Each command
prints the tools it starts, so one can be run again by itself.

## Comments and docs

Terse, constraint-only, present tense. State the constraint and why it holds, not
what changed. No history notes, no references to external trackers or work
items, no cross-repository references.

## Route target kinds

A conversation route targets one of three kinds — `agent`, `tool` or `session`.
Every route-level feature is DESIGNED for every kind; behavior that differs by
kind is implemented and tested for each kind. A kind asymmetry may exist only as
an explicitly documented decision naming the kinds; an undocumented asymmetry is
a defect. A mechanism identical for every kind by construction needs no
per-kind duplicate test.

## Rules

- Release notes are generated onto the GitHub Release.
- Loud errors: a failure fails the run. No silent fallbacks, no `|| true`, no
  swallowed exceptions, no compatibility shims.
- The workflows under `.github/workflows/` are the source of truth for commands;
  keep this file in step with them.
- `.github/actions/first-party-npm-majors` gates first-party scoped npm pins
  (default `@tai42`): a front-end dependency a full major behind its latest
  published release fails CI; minors and patches stay quiet for the update bot.
  Scope and registry are action inputs; it self-skips when no matching
  dependency is present.
- The workspace makes every package physically importable from every other, so
  the layers contract in the root `pyproject.toml` (`[tool.importlinter]`) is the
  guard against illegal cross-package imports. `uv run --no-sync lint-imports`
  from the root checks it.
