// Tests for python-workspace.js. Each release test builds a throw-away git
// repository with a release-please config naming the plugin, a manifest, release
// tags and pending commits, then builds the release pull request with
// release-please's own Manifest over the local clone. The range query is a stub
// that records what it is asked; the last test asks the real range_sync.py.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { after, test } from 'node:test';

import { Manifest, setLogger } from 'release-please';
import { GitHubApi } from 'release-please/build/src/github-api.js';
import { LocalGitHub } from 'release-please/build/src/local-github.js';

import { PythonWorkspace, registerPythonWorkspace } from './python-workspace.js';

const WORKSPACE_ROOT = path.resolve(import.meta.dirname, '..', '..');

const dropped = () => undefined;
const silent = { error: dropped, warn: dropped, info: dropped, debug: dropped, trace: dropped };
setLogger(silent);

// The local clone, with its release tags standing in for GitHub releases and no
// release pull requests merged before.
class TagReleases extends LocalGitHub {
  /**
   * @param {GitHubApi} api
   * @param {string} repo
   */
  constructor(api, repo) {
    super(api.repository, api, repo, { logger: silent });
    this.repo = repo;
  }

  /** @override */
  async *releaseIterator() {
    const refs = execFileSync(
      'git',
      ['for-each-ref', 'refs/tags', '--format=%(refname:short)|%(objectname)'],
      {
        cwd: this.repo,
        encoding: 'utf8',
      },
    );
    for (const line of refs.split('\n')) {
      if (!line) continue;
      const [name, sha] = line.split('|');
      assert.ok(name && sha);
      yield { id: 0, url: '', name, tagName: name, sha, notes: '' };
    }
  }

  /** @override */
  async *pullRequestIterator() {
    yield* [];
  }
}

/** @param {string} repo */
async function localClone(repo) {
  const api = await GitHubApi.create({ owner: 'local', repo: 'test', defaultBranch: 'main' });
  return new TagReleases(api, repo);
}

const VERSIONS = { core: '1.0.0', 'dep-a': '2.0.0', 'dep-b': '3.1.0', leaf: '0.5.0' };

// The packages of the release-please config: every unit of VERSIONS, python by default.
const PACKAGES = Object.fromEntries(
  Object.keys(VERSIONS).map((name) => [name, { 'package-name': name, component: name }]),
);

/** @param {Record<string, import('release-please/build/src/manifest.js').ReleaserPackageConfig>} packages */
function releaseConfig(packages) {
  return JSON.stringify({
    'release-type': 'python',
    'include-component-in-tag': true,
    'draft-pull-request': true,
    plugins: [{ type: 'python-workspace' }],
    packages,
  });
}

/** @typedef {{message: string, files: Record<string, string>}} PendingCommit */

/**
 * A pending commit that adds a node package, never released, to the config and the manifest.
 *
 * @type {PendingCommit}
 */
const NODE_PACKAGE = {
  message: 'feat: add the helper package',
  files: {
    'release-please-config.json': releaseConfig({
      ...PACKAGES,
      'core/helper': {
        'release-type': 'node',
        'package-name': '@acme/helper',
        component: 'helper',
        'skip-changelog': true,
      },
    }),
    '.release-please-manifest.json': JSON.stringify({ ...VERSIONS, 'core/helper': '0.0.0' }),
    'core/helper/package.json': '{\n  "name": "@acme/helper",\n  "version": "0.0.0"\n}\n',
  },
};

/** @type {string[]} */
const repositories = [];
after(() => {
  for (const repo of repositories) fs.rmSync(repo, { recursive: true, force: true });
});

/**
 * A repository released at VERSIONS (each tagged), then the `pending` commits.
 *
 * @param {PendingCommit[]} pending
 */
function repository(pending) {
  const repo = fs.mkdtempSync(path.join(os.tmpdir(), 'python-workspace-test-'));
  repositories.push(repo);
  /** @param {string[]} args */
  const git = (...args) =>
    execFileSync(
      'git',
      [
        '-c',
        'user.name=Alice',
        '-c',
        'user.email=alice@example.com',
        '-c',
        'commit.gpgsign=false',
        ...args,
      ],
      {
        cwd: repo,
        encoding: 'utf8',
      },
    ).trim();
  /** @param {PendingCommit['files']} files */
  const write = (files) => {
    for (const [file, content] of Object.entries(files)) {
      fs.mkdirSync(path.dirname(path.join(repo, file)), { recursive: true });
      fs.writeFileSync(path.join(repo, file), content);
    }
  };
  write({
    'release-please-config.json': releaseConfig(PACKAGES),
    '.release-please-manifest.json': JSON.stringify(VERSIONS),
    ...Object.fromEntries(
      Object.entries(VERSIONS).map(([name, version]) => [
        `${name}/pyproject.toml`,
        `[project]\nname = "${name}"\nversion = "${version}"\n`,
      ]),
    ),
  });
  git('init', '--quiet', '--initial-branch=main');
  git('add', '--all');
  git('commit', '--quiet', '-m', 'chore: initial');
  for (const [name, version] of Object.entries(VERSIONS)) git('tag', `${name}-v${version}`);
  for (const { message, files } of pending) {
    write(files);
    git('add', '--all');
    git('commit', '--quiet', '-m', message);
  }
  return repo;
}

/** @typedef {PythonWorkspace['query']} RangeQuery */

/**
 * The stub query: `answer()` is the members list; every call is recorded.
 *
 * @param {() => Awaited<ReturnType<RangeQuery>>} answer
 */
function stubQuery(answer) {
  /** @type {Parameters<RangeQuery>[0][]} */
  const calls = [];
  /** @type {RangeQuery} */
  const query = async (versions) => {
    calls.push(versions);
    return answer();
  };
  return { calls, query };
}

const CORE_RANGE = {
  file: 'dep-a/pyproject.toml',
  subject: 'core',
  from: 'core>=1.0,<2',
  to: 'core>=2.0,<3',
};

/**
 * @param {string} repo
 * @param {RangeQuery} query
 */
async function releasePullRequest(repo, query) {
  registerPythonWorkspace({ root: repo, query });
  const manifest = await Manifest.fromManifest(
    await localClone(repo),
    'main',
    undefined,
    undefined,
    { logger: silent },
  );
  const prs = await manifest.buildPullRequests();
  const [pr] = prs;
  assert.ok(pr);
  assert.equal(prs.length, 1);
  return pr;
}

/** @typedef {Awaited<ReturnType<typeof releasePullRequest>>} ReleasePullRequest */

/** @param {ReleasePullRequest} pr */
function released(pr) {
  return Object.fromEntries(
    pr.body.releaseData.map((data) => [data.component, data.version?.toString()]),
  );
}

/**
 * The release pull request's update of the file at `file`.
 *
 * @param {ReleasePullRequest} pr
 * @param {string} file
 */
function updateOf(pr, file) {
  const update = pr.updates.find((u) => u.path === file);
  assert.ok(update, `the release writes ${file}`);
  return update;
}

/**
 * The release notes of `component`.
 *
 * @param {ReleasePullRequest} pr
 * @param {string} component
 */
function notesOf(pr, component) {
  const data = pr.body.releaseData.find((release) => release.component === component);
  assert.ok(data, `${component} is released`);
  return data.notes;
}

/**
 * The manifest the release pull request writes.
 *
 * @param {ReleasePullRequest} pr
 */
function manifestVersions(pr) {
  const update = updateOf(pr, '.release-please-manifest.json');
  return JSON.parse(update.updater.updateContent(JSON.stringify(VERSIONS)));
}

const CORE_MAJOR = [{ message: 'feat!: break core', files: { 'core/api.py': 'x = 1\n' } }];

test('a core major releases exactly the members the query names, each as a patch', async () => {
  const repo = repository(CORE_MAJOR);
  const { calls, query } = stubQuery(() => [{ path: 'dep-a', changes: [CORE_RANGE] }]);
  const pr = await releasePullRequest(repo, query);
  assert.deepEqual(released(pr), { core: '2.0.0', 'dep-a': '2.0.1' });
  assert.deepEqual(calls, [{ core: '2.0.0' }, { core: '2.0.0', 'dep-a': '2.0.1' }]);
  assert.equal(manifestVersions(pr)['dep-a'], '2.0.1');
  const notes = notesOf(pr, 'dep-a');
  assert.match(notes, /### Dependencies/);
  assert.match(notes, /dep-a\/pyproject\.toml: `core>=1\.0,<2` → `core>=2\.0,<3`/);
  assert.ok(updateOf(pr, 'dep-a/pyproject.toml'), 'the forced release bumps its pyproject version');
  assert.equal(pr.draft, true, 'the release pull request stays a draft as configured');
});

test('a release that moves no range adds nothing', async () => {
  const repo = repository([{ message: 'fix: patch core', files: { 'core/api.py': 'x = 2\n' } }]);
  const { calls, query } = stubQuery(() => []);
  const pr = await releasePullRequest(repo, query);
  assert.deepEqual(released(pr), { core: '1.0.1' });
  assert.deepEqual(calls, [{ core: '1.0.1' }]);
});

test('a member already in the release is not released twice and carries the range notes', async () => {
  const repo = repository([
    ...CORE_MAJOR,
    { message: 'feat: grow dep-b', files: { 'dep-b/api.py': 'y = 1\n' } },
  ]);
  const depB = {
    file: 'dep-b/pyproject.toml',
    subject: 'core',
    from: 'core>=1.0,<2',
    to: 'core>=2.0,<3',
  };
  const { calls, query } = stubQuery(() => [
    { path: 'dep-a', changes: [CORE_RANGE] },
    { path: 'dep-b', changes: [depB] },
  ]);
  const pr = await releasePullRequest(repo, query);
  assert.deepEqual(pr.body.releaseData.map((data) => data.component).sort(), [
    'core',
    'dep-a',
    'dep-b',
  ]);
  assert.deepEqual(released(pr), { core: '2.0.0', 'dep-a': '2.0.1', 'dep-b': '3.2.0' });
  assert.deepEqual(calls[0], { core: '2.0.0', 'dep-b': '3.2.0' });
  assert.match(notesOf(pr, 'dep-b'), /dep-b\/pyproject\.toml/);
});

test('a node package is released beside the workspace and the query is not asked about it', async () => {
  const repo = repository([...CORE_MAJOR, NODE_PACKAGE]);
  const { calls, query } = stubQuery(() => [{ path: 'dep-a', changes: [CORE_RANGE] }]);
  const pr = await releasePullRequest(repo, query);
  assert.deepEqual(released(pr), { core: '2.0.0', 'dep-a': '2.0.1', helper: '1.0.0' });
  assert.deepEqual(calls, [{ core: '2.0.0' }, { core: '2.0.0', 'dep-a': '2.0.1' }]);
  assert.equal(manifestVersions(pr)['core/helper'], '1.0.0');
  assert.equal(manifestVersions(pr)['dep-a'], '2.0.1');
  const versionUpdate = updateOf(pr, 'core/helper/package.json');
  assert.equal(
    JSON.parse(versionUpdate.updater.updateContent('{"version": "0.0.0"}')).version,
    '1.0.0',
  );
});

test('a release of a node package alone asks nothing and opens the one release pull request', async () => {
  const repo = repository([NODE_PACKAGE]);
  const { calls, query } = stubQuery(() => []);
  const pr = await releasePullRequest(repo, query);
  assert.deepEqual(released(pr), { helper: '1.0.0' });
  assert.deepEqual(calls, []);
  assert.equal(pr.headRefName, 'release-please--branches--main');
});

test('a unit with moved ranges outside the release-please config is refused loudly', async () => {
  const repo = repository(CORE_MAJOR);
  const { query } = stubQuery(() => [{ path: 'stray', changes: [CORE_RANGE] }]);
  await assert.rejects(
    releasePullRequest(repo, query),
    /stray is not a package of the release-please config/,
  );
});

test('a failing query fails the release', async () => {
  const repo = repository(CORE_MAJOR);
  const query = async () => {
    throw new Error('query refused');
  };
  await assert.rejects(releasePullRequest(repo, query), /query refused/);
});

test('the default query asks range_sync.py over the workspace root', async () => {
  const manifest = JSON.parse(
    fs.readFileSync(path.join(WORKSPACE_ROOT, '.release-please-manifest.json'), 'utf8'),
  );
  const plugin = new PythonWorkspace(
    await localClone(WORKSPACE_ROOT),
    'main',
    {},
    { root: WORKSPACE_ROOT, logger: silent },
  );
  assert.deepEqual(await plugin.query({ 'core/contract': manifest['core/contract'] }), []);
  const major = `${Number(manifest['core/contract'].split('.')[0]) + 1}.0.0`;
  const members = await plugin.query({ 'core/contract': major });
  assert.ok(members.some((member) => member.path === 'core/kit'));
  await assert.rejects(
    plugin.query({ 'core/nonesuch': '1.0.0' }),
    /range_sync\.py --query exited 1/,
  );
});

test('a workspace root or a query is required', async () => {
  const clone = await localClone(WORKSPACE_ROOT);
  assert.throws(
    () => new PythonWorkspace(clone, 'main', {}, { logger: silent }),
    /a workspace root is required/,
  );
});
