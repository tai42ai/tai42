import { fileURLToPath } from "node:url";
import {
  defineConfig,
  devices,
  type ReporterDescription,
} from "@playwright/test";

import {
  API_KEY,
  IDP_PORT,
  LLM_PORT,
  MP_ADMIN_TOKEN,
  MP_PORT,
  MP_WEB_PORT,
  OAUTH_MCP_PORT,
  SETUP_PORT,
  UI_PORT,
} from "./tests/helpers";
import { FETCH_STREAMS_TAG } from "./tests/engine-tags";
import { TARGET, TARGETS_DIR } from "./tests/target";

/**
 * The live browser-e2e harness. The Studio is SERVED BY THE SKELETON (never
 * `vite preview`): the skeleton stamps the import map + CSP nonce into
 * index.html at serve time and serves plugin bundles under
 * `/api/plugins/{name}/studio/`, so only a real skeleton exercises the serving
 * seam. `webServer` runs the console script that boots the `studio_stack`
 * profile (multi-worker skeleton + backend + metrics, access control ON, the
 * built dist served) on a KNOWN port; Playwright polls it, then owns its
 * lifecycle. With `TAI_E2E_TARGET` set there is no `webServer`: the run builds no
 * stack and drives that running stack instead, and the left-out reporter in both
 * reporter lists leaves out of the run the tests the target cannot serve.
 *
 * The stack boot needs loopback Redis + Postgres from `docker compose up -d`
 * (repo root) and the built Studio dist. The port/key/llm-port defaults here
 * MUST match `tai42_e2e.studio_runner.StudioRunnerSettings`, and are forwarded to
 * the runner so both sides agree on the origin.
 */
// The pinned ports/key/token are defined once in ./tests/helpers.ts (the specs
// read the same constants), so config, runner, and specs agree on one origin.
// The target (TAI_E2E_TARGET) when the run drives one — no stack is built — else the
// stack this run boots.
const baseURL = TARGET?.url ?? `http://127.0.0.1:${String(UI_PORT)}`;

/** Leaves out of the run the tests the target cannot serve. */
const leftOutReporter: ReporterDescription = [
  "@tai42/e2e-playwright-target/left-out-reporter",
  { targetsDir: TARGETS_DIR },
];

/** A pattern for each named spec file under `testDir`. */
function specFiles(...names: string[]): RegExp[] {
  return names.map((name) => new RegExp(`(^|/)${name}\\.spec\\.ts$`));
}

/** The opt-in specs whose flag is not `1`: every project leaves them out of the run. */
const notOptedIn = specFiles(
  ...(process.env.TAI_E2E_MARKETPLACE === "1"
    ? []
    : ["marketplace", "marketplace-connectors"]),
  ...(process.env.TAI_E2E_MARKETPLACE_SITE === "1"
    ? []
    : ["marketplace-web", "viewport-sweep", "a11y-audit"]),
);

/** The specs the widening browsers leave out: they run on chromium alone. */
const chromiumOnly = specFiles(
  "viewport-sweep",
  "a11y-audit",
  "project-selection",
  "login",
);

export default defineConfig({
  testDir: "./tests",
  // CI stamps the resolved tai-studio commit into the HTML report as provenance;
  // a local run without the env var records an empty string, never `undefined`.
  metadata: { "tai-studio-sha": process.env.TAI_STUDIO_SHA ?? "" },
  // One shared live stack: serial, no auto-rerun (a flaky UI e2e is a real race
  // until proven otherwise — the no-auto-rerun policy).
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: !!process.env.CI,
  // Per-test budget. Reload-heavy specs (env writes, connector ops, secret ops, fleet
  // convergence) drive several MULTIWORKER reload cycles, each awaiting a sibling's reload
  // reply up to the bus apply_timeout (30s) and 5-15s in practice under CI contention; a spec
  // with a handful of them legitimately sums past the old 60s ceiling on a slow CI runner and
  // times the WHOLE test out (a rotating tail: a different reload-heavy spec trips it each run).
  // 120s gives that accumulation room without hiding a genuine hang (a real stall still fails,
  // just later). Local single-worker runs finish these in a fraction of the budget.
  timeout: 120_000,
  expect: { timeout: 10_000 },
  reporter: process.env.CI
    ? [
        ["github"],
        leftOutReporter,
        ["html", { open: "never" }],
        ["junit", { outputFile: "junit.xml" }],
      ]
    : [["list"], leftOutReporter, ["junit", { outputFile: "junit.xml" }]],
  use: {
    baseURL,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  // The specs run on chromium as the PR/default browser; firefox + webkit widen
  // the matrix when the ui suite changed or the CI run is manual (the workflow's
  // `run_browsers` gate). Every project shares the one webServer and the tall
  // viewport below, and leaves the opt-in specs whose flag is off out of the run.
  // The cross-viewport / a11y sweep lives in `viewport-sweep.spec.ts` and the
  // accessibility audit in `a11y-audit.spec.ts`: each sets its own per-test
  // viewport/theme, so the two widening browsers leave them out rather than laying
  // out the whole 320-1920 ladder — and re-running the axe pass — three times over.
  // `project-selection.spec.ts` drives no browser, so it too runs on chromium alone.
  // `login.spec.ts` drives its OWN stack (the unseeded setup stack on SETUP_URL, via a
  // file-level `test.use({ baseURL })`) whose setup flow mutates that stack once, so a
  // second engine would find the deployment already initialized: the widening browsers
  // leave it out too. A project's `testIgnore` reaches that project alone, so the CI
  // `--project=chromium` run still runs every one of these specs.
  projects: [
    {
      name: "chromium",
      testIgnore: notOptedIn,
      // Override the desktop default's 720px height: the compose/create dialogs
      // grow once a base tool/agent is chosen (they render the tool's input hints),
      // and the modal does not scroll its own body, so a short viewport pushes the
      // submit button below the fold where it is unreachable. A tall viewport keeps
      // the whole dialog — including its footer buttons — on screen. The two
      // widening browsers inherit the same tall viewport for the same reason.
      use: {
        ...devices["Desktop Chrome"],
        viewport: { width: 1280, height: 1600 },
      },
    },
    {
      name: "firefox",
      testIgnore: [...notOptedIn, ...chromiumOnly],
      use: {
        ...devices["Desktop Firefox"],
        viewport: { width: 1280, height: 1600 },
      },
    },
    {
      name: "webkit",
      testIgnore: [...notOptedIn, ...chromiumOnly],
      // Linux WebKit delivers fetch-streams unreliably: the tests rendering one are left
      // out of this engine's run, and chromium + firefox cover the stream path.
      grepInvert: new RegExp(FETCH_STREAMS_TAG),
      use: {
        ...devices["Desktop Safari"],
        viewport: { width: 1280, height: 1600 },
      },
    },
  ],
  // One runner process boots BOTH live stacks: the SEEDED studio stack the API-key-paste
  // specs share (on `baseURL`, 8770) and the UNSEEDED accounts-enabled studio stack the login
  // spec drives its `needs_setup` flow against (on SETUP_URL, 8780). The two cannot be one
  // stack — the key-paste specs need a pre-seeded pinned key (an owner exists, `needs_setup`
  // false) while the login spec needs no owner (`needs_setup` true) — and they must share ONE
  // process: the harness's Redis-DB allocator tracks its in-use set in memory, so two runner
  // processes would collide on the shared server. The runner brings the setup stack up before
  // the seeded one, so both are ready by the time Playwright sees this `url` respond.
  webServer: TARGET
    ? undefined
    : {
        // Invoke the console script DIRECTLY from the project venv rather than through
        // `uv run`: `uv run` is a supervisor that exits as soon as it forwards the
        // shutdown signal, so Playwright then sees its tracked webServer process gone
        // and SIGKILLs the whole tree — cutting the runner's teardown short and
        // orphaning the stack (a leaked `tai serve` holding the fixed port, which a
        // reused-server rerun then serves in a degraded state). With the runner as
        // Playwright's direct child, the SIGTERM below reaches its own handler and its
        // grace window covers the full leak-checked teardown. `uv sync` (CI) / a local
        // `uv run` first materializes this venv.
        command: "../.venv/bin/tai42-e2e-studio-stack",
        // cwd is the tai42-e2e project (`e2e/`, one level up); the uv workspace venv
        // holding the console script lives at the monorepo root, one level above that.
        cwd: "..",
        url: baseURL,
        reuseExistingServer: !process.env.CI,
        // The runner spawns each stack process as its OWN session leader (for
        // leak-checked teardown), so they are NOT in the webServer's process group —
        // only the runner's own SIGTERM handler reaps them. Give it a real SIGTERM +
        // grace window so it can run that teardown before Playwright SIGKILLs it;
        // without this the stack orphans and a reused-server rerun serves a degraded
        // stack (e.g. a dead LLM stub).
        gracefulShutdown: { signal: "SIGTERM", timeout: 30_000 },
        // The runner brings up a multi-process stack against Docker services; give
        // it room on a cold boot.
        timeout: 300_000,
        stdout: "pipe",
        stderr: "pipe",
        env: {
          // The per-run handoff the specs read next to this file (helpers.ts).
          TAI_E2E_STACK_HANDOFF: fileURLToPath(
            new URL("./.stack-handoff.json", import.meta.url),
          ),
          TAI_E2E_UI_PORT: String(UI_PORT),
          TAI_E2E_UI_LLM_PORT: String(LLM_PORT),
          TAI_E2E_UI_IDP_PORT: String(IDP_PORT),
          TAI_E2E_UI_OAUTH_MCP_PORT: String(OAUTH_MCP_PORT),
          TAI_E2E_UI_API_KEY: API_KEY,
          // The opt-in marketplace gates + their pinned coordinates. With the first unset
          // the runner boots nothing marketplace-flavored and the specs are left out of the
          // run; the pnpm site build (only under the second) lands inside the timeout above.
          TAI_E2E_MARKETPLACE: process.env.TAI_E2E_MARKETPLACE ?? "0",
          TAI_E2E_MARKETPLACE_SITE:
            process.env.TAI_E2E_MARKETPLACE_SITE ?? "0",
          TAI_E2E_UI_MP_PORT: String(MP_PORT),
          TAI_E2E_UI_MP_WEB_PORT: String(MP_WEB_PORT),
          TAI_E2E_UI_MP_ADMIN_TOKEN: MP_ADMIN_TOKEN,
          // The login spec's unseeded setup stack rides on this second port in the same runner.
          TAI_E2E_UI_SETUP_PORT: String(SETUP_PORT),
        },
      },
});
