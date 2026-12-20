/**
 * The left-out reporter's own test: Playwright runs the spec set in `fixtures/left-out/`
 * (two projects) against a stand-in target this test serves, and the run keeps only what
 * the target can serve. The stand-in answers `/api/system/kinds` behind its key with
 * storage on and accounts off, and the bare origin provides no declared fact.
 *
 * Chromium-only: it drives no browser, so the firefox/webkit projects `testIgnore` it.
 */
import { spawn } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { expect } from '@playwright/test';

import { needs, test } from './needs';

const KEY = 'sk-left-out-test';
const KINDS = [
  { kind: 'storage', state: 'active', plugin: 'local', detail: null },
  { kind: 'accounts', state: 'off', plugin: null, detail: 'no accounts provider registered' },
];
const FIXTURE = fileURLToPath(new URL('../fixtures/left-out/', import.meta.url));
const CLI = fileURLToPath(import.meta.resolve('@playwright/test/cli'));

interface Run {
  code: number | null;
  output: string;
  /** Where the run writes its JUnit report. */
  junitFile: string;
}

test.describe('', { tag: needs('no-stack') }, () => {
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
    await new Promise<void>((resolve, reject) => server.close((error) => (error ? reject(error) : resolve())));
    rmSync(scratch, { recursive: true, force: true });
  });

  /** Runs the fixture set against the stand-in target, writing its JUnit report and test output under the scratch directory. */
  async function runFixture(name: string, ...args: string[]): Promise<Run> {
    const junitFile = join(scratch, `${name}.xml`);
    const env = {
      ...process.env,
      TAI_E2E_TARGET: targetUrl,
      TAI_E2E_KEY: KEY,
      PLAYWRIGHT_JUNIT_OUTPUT_FILE: junitFile,
      FORCE_COLOR: '0',
    };
    const child = spawn(
      process.execPath,
      [CLI, 'test', '--config', join(FIXTURE, 'playwright.config.ts'), '--output', join(scratch, name), ...args],
      { cwd: FIXTURE, env, stdio: ['ignore', 'pipe', 'pipe'] },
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

  test('runs only the tests the target can serve and states each reason with its count', async () => {
    const run = await runFixture('selection', 'selection.spec.ts');

    expect(run.code, run.output).toBe(0);
    expect(run.output).toContain('2 passed');
    expect(run.output).toContain(
      [
        `left out against the e2e target ${targetUrl}`,
        '2 tests: needs process (control of the stack\'s processes): only a stack this run builds has it',
        '2 tests: no needs declared: built-stack only',
        '2 tests: target does not provide mutable (tests may change stack-wide state)',
        '2 tests: target reports kind accounts off',
      ].join('\n'),
    );
    const junit = readFileSync(run.junitFile, 'utf8');
    const suites = /<testsuites [^>]*tests="(\d+)"[^>]*skipped="(\d+)"/.exec(junit);
    expect(suites?.slice(1)).toEqual(['2', '0']);
    const cases = [...junit.matchAll(/<testcase name="([^"]*)"/g)].map((match) => match[1]);
    expect(cases).toEqual(['met', 'met']);
  });

  test('a run the target leaves nothing of finds no tests', async () => {
    const run = await runFixture('empty', 'undeclared-only.spec.ts');

    expect(run.code, run.output).toBe(1);
    expect(run.output).toContain('2 tests: no needs declared: built-stack only');
    expect(run.output).toContain('No tests found');
  });
});
