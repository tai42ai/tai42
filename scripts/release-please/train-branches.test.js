// Tests for train-branches.js: the head branch names release-please opens its
// release pull request from, for the config at a commit.

import assert from 'node:assert/strict';
import { execFile, execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';

const SCRIPT = path.join(import.meta.dirname, 'train-branches.js');

/**
 * @param {import('release-please/build/src/manifest.js').ManifestConfig} config
 * @param {Record<string, string>} manifest
 */
function repository(config, manifest) {
  const repo = fs.mkdtempSync(path.join(os.tmpdir(), 'train-branches-test-'));
  /** @param {string[]} args */
  const git = (...args) =>
    execFileSync('git', ['-c', 'user.name=Alice', '-c', 'user.email=alice@example.com', ...args], {
      cwd: repo,
      encoding: 'utf8',
    }).trim();
  git('init', '--quiet', '--initial-branch=main');
  fs.writeFileSync(path.join(repo, 'release-please-config.json'), JSON.stringify(config));
  fs.writeFileSync(path.join(repo, '.release-please-manifest.json'), JSON.stringify(manifest));
  git('add', '--all');
  git('commit', '--quiet', '-m', 'chore: initial');
  return { repo, base: git('rev-parse', 'HEAD') };
}

/**
 * @param {object} request
 * @returns {Promise<{code: number | string | null | undefined, stdout: string, stderr: string}>}
 */
function run(request) {
  return new Promise((resolve) => {
    const child = execFile('node', [SCRIPT], { encoding: 'utf8' }, (error, stdout, stderr) =>
      resolve({ code: error ? error.code : 0, stdout, stderr }),
    );
    assert.ok(child.stdin);
    child.stdin.end(JSON.stringify(request));
  });
}

const TWO = {
  'release-type': 'python',
  packages: { pkg: { 'package-name': 'pkg' }, other: { 'package-name': 'other' } },
};
const VERSIONS = { pkg: '1.0.0', other: '2.0.0' };

test('a combined release pull request has the one default branch', async () => {
  const { repo, base } = repository(TWO, VERSIONS);
  const outcome = await run({ repo, base, baseBranch: 'main' });
  assert.equal(outcome.code, 0, outcome.stderr);
  assert.deepEqual(JSON.parse(outcome.stdout), { branches: ['release-please--branches--main'] });
});

test('the branch follows the base branch', async () => {
  const { repo, base } = repository(TWO, VERSIONS);
  const outcome = await run({ repo, base, baseBranch: 'develop' });
  assert.deepEqual(JSON.parse(outcome.stdout), { branches: ['release-please--branches--develop'] });
});

test('separate pull requests are refused loudly', async () => {
  const { repo, base } = repository({ ...TWO, 'separate-pull-requests': true }, VERSIONS);
  const outcome = await run({ repo, base, baseBranch: 'main' });
  assert.equal(outcome.code, 1);
  assert.match(outcome.stderr, /separate release pull requests/);
});

test('a package with its own separate pull request is refused loudly', async () => {
  const config = {
    ...TWO,
    packages: {
      ...TWO.packages,
      other: { 'package-name': 'other', 'separate-pull-requests': true },
    },
  };
  const { repo, base } = repository(config, VERSIONS);
  const outcome = await run({ repo, base, baseBranch: 'main' });
  assert.equal(outcome.code, 1);
  assert.match(outcome.stderr, /other/);
});

test('a single-package config, which release-please releases on its own branch, is refused loudly', async () => {
  const { repo, base } = repository(
    { 'release-type': 'python', packages: { pkg: { 'package-name': 'pkg' } } },
    { pkg: '1.0.0' },
  );
  const outcome = await run({ repo, base, baseBranch: 'main' });
  assert.equal(outcome.code, 1);
  assert.match(outcome.stderr, /separate release pull requests/);
});
