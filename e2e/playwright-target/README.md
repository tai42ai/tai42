# @tai42/e2e-playwright-target

A test helper for Playwright suites that drive a tai42 stack. It lets a suite run against a
stack that is already running instead of building its own, and leaves out of that run the
tests the stack cannot serve.

- `TAI_E2E_TARGET` names the running stack.
- Each test declares what it needs, as tags.
- A reporter asks the stack what it has on, and excludes each test the stack cannot serve
  before any test runs.

With `TAI_E2E_TARGET` unset the suite builds its own stack and the package changes nothing.

## Install

```bash
pnpm add -D @tai42/e2e-playwright-target
```

Needs Node 22 or later and `@playwright/test` 1.62 or later.

## Name the target

```ts
// tests/target.ts
import { fileURLToPath } from 'node:url';
import { resolveTarget } from '@tai42/e2e-playwright-target';

export const TARGETS_DIR = fileURLToPath(new URL('../targets/', import.meta.url));
export const TARGET = resolveTarget(TARGETS_DIR);
```

This is for a project whose `package.json` has `"type": "module"`. In a project without it,
`import.meta` cannot be loaded; there `TARGETS_DIR` is built from `__dirname`:

```ts
import path from 'node:path';

export const TARGETS_DIR = path.join(__dirname, '../targets/');
```

`TARGET` is `undefined` when `TAI_E2E_TARGET` is unset or empty. Otherwise it holds the
stack's `url`, its login `key`, the variable the key came from (`keyEnv`) and the facts the
target `provides`. `TAI_E2E_TARGET` is one of:

- a bare origin, `https://stack.example.com`, with the login key in `TAI_E2E_KEY`;
- the name of a file in the targets directory: `staging` reads `staging.yml`;
- the path of such a file, ending in `.yml`.

```yaml
url: https://stack.example.com
key_env: TAI_E2E_KEY # the NAME of the variable holding the login key, never the key
provides: # facts the stack cannot report about itself
  - probe-tools
  - mutable
```

## Add the reporter

```ts
// playwright.config.ts
import { defineConfig } from '@playwright/test';
import { TARGET, TARGETS_DIR } from './tests/target';

export default defineConfig({
  use: { baseURL: TARGET?.url ?? 'http://127.0.0.1:8000' },
  webServer: TARGET ? undefined : {/* builds the suite's own stack */},
  reporter: [
    ['list'],
    ['@tai42/e2e-playwright-target/left-out-reporter', { targetsDir: TARGETS_DIR }],
  ],
});
```

Against a target it reads the stack's `GET /api/system/kinds` once and prints how many tests
it left out, per reason. `--reporter` on the command line replaces the config's reporter
list, so such a run leaves nothing out.

## Declare what a test needs

```ts
import { test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

// The whole file, in an untitled group that leaves the test titles as written.
test.describe('', { tag: needs('kind:storage') }, () => {
  // A group that needs more adds its own.
  test.describe('an edit', { tag: needs('mutable') }, () => {
    /* ... */
  });
});
```

| Need                                                                                                                       | Met by                                                                         |
| -------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| `kind:<kind>`, `kind:<kind>:<name>`                                                                                        | the stack reports that kind on (and names `<name>`)                            |
| `off:<kind>`                                                                                                               | the stack reports that kind off                                                |
| `probe-tools`, `mutable`, `package-runners`                                                                                | the target file lists it under `provides`                                      |
| `process`, `store`, `files`, `helper`, `setting`, `topology`, `cli`, `metrics`, `second-stack`, `fixture-page`, `no-stack` | only a stack the run builds; text after a `:` is for the reader (`helper:llm`) |

A test that needs nothing more than the page and the login key declares `needs()`. A test
that declares nothing is left out against a target. An unknown need throws.

Playwright always runs setup and teardown projects in full, so their tests cannot be left
out. Declare `needs()` on each of them: against a target, a setup or teardown test that
declares nothing, or a need the target does not meet, stops the run with an error.

`needs` returns the tag `@needs` and one `@need:<need>` per need, so a project can select
tests by them with `grep`.

## License

Apache-2.0
