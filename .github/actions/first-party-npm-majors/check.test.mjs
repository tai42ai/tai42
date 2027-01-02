// Tests for the first-party-npm-majors check. Synthetic package.json fixtures
// in a temp tree, a mock registry fetch — no network. Run with: node --test.

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import process from 'node:process';
import { after, beforeEach, test } from 'node:test';

import { compareKeys, rangeCeilingKey, run, versionKey } from './check.mjs';

/** @type {string[]} */
const tempRoots = [];

/** @param {Record<string, string | object>} manifests */
async function makeTree(manifests) {
  const root = await mkdtemp(join(tmpdir(), 'fp-npm-majors-'));
  tempRoots.push(root);
  for (const [relpath, manifest] of Object.entries(manifests)) {
    const full = join(root, relpath);
    await mkdir(join(full, '..'), { recursive: true });
    const body = typeof manifest === 'string' ? manifest : JSON.stringify(manifest);
    await writeFile(full, body);
  }
  return root;
}

/**
 * A mock registry: dist-tags.latest per package name, read back from the URL.
 *
 * @param {Record<string, string>} latestByName
 */
function mockRegistry(latestByName) {
  /** @type {string[]} */
  const calls = [];
  /** @param {string} url */
  const fetchImpl = async (url) => {
    const name = decodeURIComponent(new URL(url).pathname.slice(1));
    calls.push(name);
    const latest = latestByName[name];
    if (latest === undefined) {
      throw new Error(`unexpected registry call for ${name}`);
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({ 'dist-tags': { latest } }),
    };
  };
  return { fetchImpl, calls };
}

function recorder() {
  /** @type {string[]} */
  const out = [];
  /** @type {string[]} */
  const err = [];
  return {
    log: (/** @type {string} */ m) => out.push(m),
    errorLog: (/** @type {string} */ m) => err.push(m),
    out,
    err,
  };
}

after(async () => {
  await Promise.all(tempRoots.map((r) => rm(r, { recursive: true, force: true })));
});

/** @type {ReturnType<typeof recorder>} */
let rec;
beforeEach(() => {
  rec = recorder();
});

void test('a dependency a full major behind fails', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { '@tai42/studio-sdk': '^19.0.0' } },
  });
  const { fetchImpl } = mockRegistry({ '@tai42/studio-sdk': '20.1.0' });
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 1);
  assert.ok(rec.err.some((m) => m.includes('@tai42/studio-sdk')));
  assert.ok(rec.err.some((m) => m.includes('20.1.0')));
});

void test('the same major passes quietly', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { '@tai42/studio-sdk': '^19.3.0' } },
  });
  const { fetchImpl } = mockRegistry({ '@tai42/studio-sdk': '19.5.0' });
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 0);
  assert.equal(rec.err.length, 0);
});

void test('a pin ahead of the latest major passes quietly', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { '@tai42/studio-sdk': '^20.0.0' } },
  });
  const { fetchImpl } = mockRegistry({ '@tai42/studio-sdk': '19.3.0' });
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 0);
  assert.equal(rec.err.length, 0);
});

void test("a minor/patch behind passes quietly (the bot's job)", async () => {
  const root = await makeTree({
    'package.json': { devDependencies: { '@tai42/studio-sdk': '^19.3.0' } },
  });
  const { fetchImpl } = mockRegistry({ '@tai42/studio-sdk': '19.4.2' });
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 0);
  assert.equal(rec.err.length, 0);
});

void test('internal-source deps (workspace:/link:) are ignored', async () => {
  const root = await makeTree({
    'package.json': {
      dependencies: {
        '@tai42/studio-sdk': 'workspace:*',
        '@tai42/widgets': 'link:../widgets',
      },
    },
  });
  // No registry call must happen for an internal pin.
  const { fetchImpl, calls } = mockRegistry({});
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 0);
  assert.deepEqual(calls, []);
  assert.ok(rec.out.some((m) => m.includes('skipping')));
});

void test('an internal pin is ignored while a registry pin beside it is still gated', async () => {
  const root = await makeTree({
    'package.json': {
      dependencies: { '@tai42/studio-sdk': 'workspace:*' },
      devDependencies: { '@tai42/widgets': '^1.0.0' },
    },
  });
  const { fetchImpl, calls } = mockRegistry({ '@tai42/widgets': '2.0.0' });
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 1);
  assert.deepEqual(calls, ['@tai42/widgets']);
});

void test('no scoped dependency skips', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { react: '^19.0.0' } },
  });
  const { fetchImpl, calls } = mockRegistry({});
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 0);
  assert.deepEqual(calls, []);
  assert.ok(rec.out.some((m) => m.includes('skipping')));
});

void test('no package.json at all skips', async () => {
  const root = await makeTree({});
  const { fetchImpl, calls } = mockRegistry({});
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 0);
  assert.deepEqual(calls, []);
  assert.ok(rec.out.some((m) => m.includes('skipping')));
});

void test('a 0.x minor behind fails (0.MINOR is the major line)', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { '@tai42/studio-sdk': '^0.1.0' } },
  });
  const { fetchImpl } = mockRegistry({ '@tai42/studio-sdk': '0.2.0' });
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 1);
  assert.ok(rec.err.some((m) => m.includes('0.2.0')));
});

void test('a 0.x patch behind passes quietly', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { '@tai42/studio-sdk': '^0.2.0' } },
  });
  const { fetchImpl } = mockRegistry({ '@tai42/studio-sdk': '0.2.5' });
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 0);
  assert.equal(rec.err.length, 0);
});

void test('nested package.json files are scanned; node_modules/dist are not', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { react: '^19.0.0' } },
    'plugins/web/package.json': {
      dependencies: { '@tai42/studio-sdk': '^18.0.0' },
    },
    'node_modules/pkg/package.json': {
      dependencies: { '@tai42/studio-sdk': '^1.0.0' },
    },
    'plugins/web/dist/package.json': {
      dependencies: { '@tai42/studio-sdk': '^1.0.0' },
    },
  });
  const { fetchImpl, calls } = mockRegistry({ '@tai42/studio-sdk': '19.0.0' });
  const code = await run({ root, fetchImpl, ...rec });
  assert.equal(code, 1);
  // Queried once (cached), never for the excluded trees' behind pins.
  assert.deepEqual(calls, ['@tai42/studio-sdk']);
  assert.ok(rec.err.some((m) => m.includes('plugins/web/package.json')));
});

void test('a registry HTTP error raises loudly, never a silent pass', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { '@tai42/studio-sdk': '^19.0.0' } },
  });
  const fetchImpl = async () => ({ ok: false, status: 503, json: async () => ({}) });
  await assert.rejects(run({ root, fetchImpl, ...rec }), /returned HTTP 503/);
});

void test('a network failure raises loudly, never a silent pass', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { '@tai42/studio-sdk': '^19.0.0' } },
  });
  const fetchImpl = async () => {
    throw new Error('ENOTFOUND');
  };
  await assert.rejects(run({ root, fetchImpl, ...rec }), /failed: ENOTFOUND/);
});

void test('an unreadable range raises loudly rather than guessing', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { '@tai42/studio-sdk': '>=18 <20' } },
  });
  const { fetchImpl } = mockRegistry({ '@tai42/studio-sdk': '19.0.0' });
  await assert.rejects(run({ root, fetchImpl, ...rec }), /unsupported version range/);
});

void test('a package.json that holds null raises loudly, never a silent pass', async () => {
  const root = await makeTree({ 'package.json': 'null' });
  const { fetchImpl } = mockRegistry({});
  await assert.rejects(run({ root, fetchImpl, ...rec }), /it holds null/);
});

void test('the scope is configurable', async () => {
  const root = await makeTree({
    'package.json': { dependencies: { '@acme/kit': '^1.0.0' } },
  });
  const { fetchImpl } = mockRegistry({ '@acme/kit': '2.0.0' });
  const code = await run({ root, scope: '@acme', fetchImpl, ...rec });
  assert.equal(code, 1);
});

for (const { arg, words } of [
  { arg: '--unknown', words: 'unknown argument: --unknown' },
  { arg: '--root', words: 'missing value for --root' },
]) {
  void test(`the argument ${arg} alone exits 2 with its message alone`, () => {
    const script = join(import.meta.dirname, 'check.mjs');
    const outcome = spawnSync(process.execPath, [script, arg], { encoding: 'utf8' });
    assert.equal(outcome.status, 2);
    assert.equal(outcome.stderr, `first-party npm majors: ${words}\n`);
  });
}

void test('rangeCeilingKey covers the pin forms', () => {
  assert.deepEqual(rangeCeilingKey('^19.3.0'), [19, 0]);
  assert.deepEqual(rangeCeilingKey('~19.3.0'), [19, 0]);
  assert.deepEqual(rangeCeilingKey('19.3.0'), [19, 0]);
  assert.deepEqual(rangeCeilingKey('=19.3.0'), [19, 0]);
  assert.deepEqual(rangeCeilingKey('v19.3.0'), [19, 0]);
  assert.deepEqual(rangeCeilingKey('19'), [19, 0]);
  assert.deepEqual(rangeCeilingKey('19.x'), [19, 0]);
  assert.deepEqual(rangeCeilingKey('^0.1.2'), [0, 1]);
  assert.deepEqual(rangeCeilingKey('^0.0.3'), [0, 0]);
  assert.deepEqual(rangeCeilingKey('0.x'), [0, Infinity]);
  assert.deepEqual(rangeCeilingKey('*'), [Infinity, Infinity]);
  assert.deepEqual(rangeCeilingKey(''), [Infinity, Infinity]);
  assert.throws(() => rangeCeilingKey('>=1.0.0 <2.0.0'), /unsupported/);
  assert.throws(() => rangeCeilingKey('1 || 2'), /unsupported/);
});

void test('versionKey and compareKeys order majors and the 0.x line', () => {
  assert.deepEqual(versionKey('19.3.0'), [19, 0]);
  assert.deepEqual(versionKey('0.2.5'), [0, 2]);
  assert.equal(compareKeys([19, 0], [20, 0]) < 0, true);
  assert.equal(compareKeys([19, 0], [19, 0]), 0);
  assert.equal(compareKeys([0, 9], [1, 0]) < 0, true);
  assert.equal(compareKeys([Infinity, Infinity], [19, 0]) > 0, true);
});
