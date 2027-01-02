/**
 * The left-out reporter: Playwright runs the spec set in `fixtures/left-out/`
 * (two projects) against a stand-in target this test serves, and the run keeps only what
 * the target can serve. The stand-in answers `/api/system/kinds` behind its key with
 * storage on and accounts off, and the bare origin provides no declared fact.
 */
import { spawn } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { expect, test } from '@playwright/test';
import LeftOutReporter, {
  type LeftOutReporterOptions,
} from '@tai42/e2e-playwright-target/left-out-reporter';

const KEY = 'sk-left-out-test';
const KINDS = [
  { kind: 'storage', state: 'active', plugin: 'local', detail: null },
  { kind: 'accounts', state: 'off', plugin: null, detail: 'no accounts provider registered' },
];
const FIXTURE = fileURLToPath(new URL('./fixtures/left-out/', import.meta.url));
const CLI = fileURLToPath(import.meta.resolve('@playwright/test/cli'));

interface Run {
  code: number | null;
  output: string;
  /** Where the run writes its JUnit report. */
  junitFile: string;
}

test.describe('the left-out reporter', () => {
  let server: Server;
  let targetUrl: string;
  let scratch: string;

  test.beforeAll(async () => {
    server = createServer((request, response) => {
      const authorized = request.headers.authorization === `Bearer ${KEY}`;
      if (request.url !== '/api/system/kinds' || !authorized) {
        response.writeHead(authorized ? 404 : 401).end();
        return;
      }
      response.writeHead(200, { 'content-type': 'application/json' });
      response.end(JSON.stringify({ data: KINDS }));
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    targetUrl = `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;
    scratch = mkdtempSync(join(tmpdir(), 'left-out-'));
  });

  test.afterAll(async () => {
    await new Promise<void>((resolve, reject) =>
      server.close((error) => {
        if (error) reject(error);
        else resolve();
      }),
    );
    rmSync(scratch, { recursive: true, force: true });
  });

  /** Runs the fixture set against the stand-in target, writing its JUnit report and test output under the scratch directory. */
  async function runFixture(
    name: string,
    spec: string,
    env: Record<string, string | undefined>,
  ): Promise<Run> {
    const junitFile = join(scratch, `${name}.xml`);
    const child = spawn(
      process.execPath,
      [
        CLI,
        'test',
        '--config',
        join(FIXTURE, 'playwright.config.ts'),
        '--output',
        join(scratch, name),
        spec,
      ],
      {
        cwd: FIXTURE,
        env: { ...process.env, ...env, PLAYWRIGHT_JUNIT_OUTPUT_FILE: junitFile, FORCE_COLOR: '0' },
        stdio: ['ignore', 'pipe', 'pipe'],
      },
    );
    let output = '';
    child.stdout.on('data', (chunk: Buffer) => (output += chunk.toString()));
    child.stderr.on('data', (chunk: Buffer) => (output += chunk.toString()));
    const code = await new Promise<number | null>((resolve, reject) => {
      child.on('error', reject);
      child.on('close', resolve);
    });
    return { code, output, junitFile };
  }

  /** The names of the tests a run reported, and how many it reported skipped. */
  function reported(run: Run): { cases: string[]; skipped: string | undefined } {
    const junit = readFileSync(run.junitFile, 'utf8');
    return {
      cases: [...junit.matchAll(/<testcase name="([^"]*)"/g)].map((match) => match[1] ?? ''),
      skipped: /<testsuites [^>]*skipped="(\d+)"/.exec(junit)?.[1],
    };
  }

  test('runs only the tests the target can serve and states each reason with its count', async () => {
    const run = await runFixture('selection', 'selection.spec.ts', {
      TAI_E2E_TARGET: targetUrl,
      TAI_E2E_KEY: KEY,
    });

    expect(run.code, run.output).toBe(0);
    expect(run.output).toContain(
      [
        `left out against the e2e target ${targetUrl}`,
        "2 tests: needs process (control of the stack's processes): only a stack this run builds has it",
        '2 tests: no needs declared: built-stack only',
        '2 tests: target does not provide mutable (tests may change stack-wide state)',
        '2 tests: target reports kind accounts off',
        '2 tests: target reports kind storage on',
        "2 tests: target's storage does not name remote",
      ].join('\n'),
    );
    expect(reported(run)).toEqual({
      cases: ['met', 'met by name and by a kind off', 'met', 'met by name and by a kind off'],
      skipped: '0',
    });
  });

  test('a run the target leaves nothing of finds no tests', async () => {
    const run = await runFixture('empty', 'undeclared-only.spec.ts', {
      TAI_E2E_TARGET: targetUrl,
      TAI_E2E_KEY: KEY,
    });

    expect(run.code, run.output).toBe(1);
    expect(run.output).toContain('2 tests: no needs declared: built-stack only');
    expect(run.output).toContain('No tests found');
  });

  test('a fact the target file provides is met', async () => {
    const file = join(scratch, 'stack.yml');
    writeFileSync(file, `url: ${targetUrl}\nkey_env: STACK_KEY\nprovides: [mutable]\n`);
    const run = await runFixture('provided', 'declared-fact.spec.ts', {
      TAI_E2E_TARGET: file,
      STACK_KEY: KEY,
    });

    expect(run.code, run.output).toBe(0);
    expect(run.output).not.toContain('left out');
    expect(reported(run).cases).toEqual(['provided', 'provided']);
  });

  test('a target that refuses the key fails the run, naming the variable that holds it', async () => {
    const run = await runFixture('refused', 'selection.spec.ts', {
      TAI_E2E_TARGET: targetUrl,
      TAI_E2E_KEY: 'wrong',
    });

    expect(run.code, run.output).toBe(1);
    expect(run.output).toContain(
      `the e2e target refused ${targetUrl}/api/system/kinds (401): set the login key in $TAI_E2E_KEY`,
    );
  });

  test('a run with no target leaves nothing out', async () => {
    const run = await runFixture('no-target', 'selection.spec.ts', { TAI_E2E_TARGET: undefined });

    expect(run.code, run.output).toBe(0);
    expect(run.output).not.toContain('left out');
    expect(run.output).toContain('16 passed');
  });
});

test('the reporter refuses to run without the directory of the target files', () => {
  expect(() => new LeftOutReporter({} as LeftOutReporterOptions)).toThrow(/`targetsDir` option/);
});
