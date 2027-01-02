/**
 * The config's own selection, read from `playwright test --list` of this suite's config: each
 * project leaves the opt-in specs out while their flag is not `1`, the widening browsers leave
 * the chromium-only specs out, and webkit leaves out the tests rendering a fetch stream.
 */
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

import { expect, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { FETCH_STREAMS_TAG } from './engine-tags';

const CONFIG_DIR = fileURLToPath(new URL('..', import.meta.url));
const CLI = fileURLToPath(import.meta.resolve('@playwright/test/cli'));
const PROJECTS = ['chromium', 'firefox', 'webkit'] as const;

/** One listed test: its project, its spec file's name and its tags as the spec writes them. */
interface Listed {
  project: string;
  file: string;
  tags: string[];
}

interface ListedSuite {
  specs?: { file: string; tags: string[]; tests: { projectName: string }[] }[];
  suites?: ListedSuite[];
}

function flatten(suite: ListedSuite): Listed[] {
  const own = (suite.specs ?? []).flatMap((spec) =>
    // The JSON report names each tag without its leading `@`.
    spec.tests.map((one) => ({
      project: one.projectName,
      file: spec.file,
      tags: spec.tags.map((tag) => `@${tag}`),
    })),
  );
  return [...own, ...(suite.suites ?? []).flatMap(flatten)];
}

const FLAGS: readonly string[] = [
  'TAI_E2E_MARKETPLACE',
  'TAI_E2E_MARKETPLACE_SITE',
  'TAI_E2E_TARGET',
];

/** Every test the config lists, under the given opt-in flags (each unset where not given). */
async function listed(flags: Record<string, string>): Promise<Listed[]> {
  const inherited = Object.entries(process.env).filter(([name]) => !FLAGS.includes(name));
  const env = { ...Object.fromEntries(inherited), ...flags, FORCE_COLOR: '0' };
  const child = spawn(process.execPath, [CLI, 'test', '--list', '--reporter=json'], {
    cwd: CONFIG_DIR,
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (chunk: Buffer) => (stdout += chunk.toString()));
  child.stderr.on('data', (chunk: Buffer) => (stderr += chunk.toString()));
  const code = await new Promise<number | null>((resolve, reject) => {
    child.on('error', reject);
    child.on('close', resolve);
  });
  expect(code, stderr).toBe(0);
  return (JSON.parse(stdout) as { suites: ListedSuite[] }).suites.flatMap(flatten);
}

/** The spec files a project lists. */
function filesOf(tests: Listed[], project: string): Set<string> {
  return new Set(tests.filter((one) => one.project === project).map((one) => one.file));
}

const MARKETPLACE = 'marketplace.spec.ts';
const SITE_SPECS = ['marketplace-web.spec.ts', 'viewport-sweep.spec.ts', 'a11y-audit.spec.ts'];

test.describe('', { tag: needs('no-stack') }, () => {
  test('with no opt-in every project leaves the opt-in specs out', async () => {
    const tests = await listed({});
    for (const project of PROJECTS) {
      const files = filesOf(tests, project);
      for (const spec of [MARKETPLACE, ...SITE_SPECS])
        expect(files.has(spec), `${project} ${spec}`).toBe(false);
    }
  });

  test('the marketplace opt-in brings the marketplace spec into every project and the site specs stay out', async () => {
    const tests = await listed({ TAI_E2E_MARKETPLACE: '1' });
    for (const project of PROJECTS) {
      const files = filesOf(tests, project);
      expect(files.has(MARKETPLACE), project).toBe(true);
      for (const spec of SITE_SPECS) expect(files.has(spec), `${project} ${spec}`).toBe(false);
    }
  });

  test('the site opt-in brings the site specs into chromium and its browse spec into the widening browsers', async () => {
    const tests = await listed({ TAI_E2E_MARKETPLACE: '1', TAI_E2E_MARKETPLACE_SITE: '1' });
    const chromium = filesOf(tests, 'chromium');
    for (const spec of SITE_SPECS) expect(chromium.has(spec), spec).toBe(true);
    for (const project of ['firefox', 'webkit']) {
      const files = filesOf(tests, project);
      expect(files.has('marketplace-web.spec.ts'), project).toBe(true);
      expect(files.has('viewport-sweep.spec.ts'), project).toBe(false);
      expect(files.has('a11y-audit.spec.ts'), project).toBe(false);
    }
  });

  test('the login spec runs on chromium alone', async () => {
    const tests = await listed({});
    expect(filesOf(tests, 'chromium').has('login.spec.ts')).toBe(true);
    expect(filesOf(tests, 'firefox').has('login.spec.ts')).toBe(false);
    expect(filesOf(tests, 'webkit').has('login.spec.ts')).toBe(false);
  });

  test('webkit leaves out the tests rendering a fetch stream, which chromium and firefox run', async () => {
    const tests = await listed({});
    const streaming = (project: string) =>
      tests.filter((one) => one.project === project && one.tags.includes(FETCH_STREAMS_TAG)).length;
    expect(streaming('chromium')).toBeGreaterThan(0);
    expect(streaming('firefox')).toBe(streaming('chromium'));
    expect(streaming('webkit')).toBe(0);
  });
});
