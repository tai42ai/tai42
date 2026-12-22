// Tests for commit-files.js over a throw-away git repository, and for its use in
// run.js's manifests, with a local fake in place of GitHub's REST and GraphQL APIs.

const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const {after, before, test} = require('node:test');
const {Manifest} = require('release-please');

const {completeCommitFiles} = require('./commit-files.js');
const {gitHubManifests} = require('./run.js');

// More files than GitHub lists for one commit, with names git quotes unless asked not to.
const CHANGED = [
  'docs/a page.md',
  'docs/pagé.md',
  ...Array.from({length: 3001}, (_, n) => `pkg/${String(n).padStart(4, '0')}.txt`),
];
const GITHUB_LIMIT = 3000;
const UNKNOWN_SHA = '0123456789abcdef0123456789abcdef01234567';

let scratch;
let checkout;
let shallow;
let wide;
let merge;

function git(cwd, ...args) {
  const identity = ['-c', 'user.name=Test', '-c', 'user.email=test@example.com', '-c', 'commit.gpgsign=false'];
  return execFileSync('git', [...identity, ...args], {cwd, encoding: 'utf8'}).trim();
}

function commit(files, message) {
  for (const file of files) {
    fs.mkdirSync(path.dirname(path.join(checkout, file)), {recursive: true});
    fs.writeFileSync(path.join(checkout, file), `${file}\n`);
  }
  git(checkout, 'add', '--all');
  git(checkout, 'commit', '--quiet', '-m', message);
  return git(checkout, 'rev-parse', 'HEAD');
}

before(() => {
  scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'commit-files-test-'));
  checkout = path.join(scratch, 'checkout');
  shallow = path.join(scratch, 'shallow');
  fs.mkdirSync(checkout);
  git(checkout, 'init', '--quiet', '--initial-branch=main');
  commit(['base.txt'], 'chore: initial');
  git(checkout, 'checkout', '--quiet', '-b', 'topic');
  wide = commit(CHANGED, 'feat: many files');
  git(checkout, 'checkout', '--quiet', 'main');
  commit(['main.txt'], 'chore: main moves on');
  git(checkout, 'merge', '--quiet', '--no-ff', '-m', 'Merge topic', 'topic');
  merge = git(checkout, 'rev-parse', 'HEAD');
  git(scratch, 'clone', '--quiet', '--depth', '1', pathToFileURL(checkout).href, shallow);
});

after(() => fs.rmSync(scratch, {recursive: true, force: true}));

// A client whose GitHub lists the first `count` of the changed files.
function clientListing(count) {
  const asked = [];
  const github = {
    getCommitFiles: async sha => {
      asked.push(sha);
      return CHANGED.slice(0, count);
    },
  };
  return {github, asked};
}

test('a list under the limit is the one GitHub gives', async () => {
  const {github, asked} = clientListing(GITHUB_LIMIT - 1);
  // The shallow clone would be refused if the checkout were read.
  const files = await completeCommitFiles(github, shallow).getCommitFiles(wide);
  assert.deepEqual(files, CHANGED.slice(0, GITHUB_LIMIT - 1));
  assert.deepEqual(asked, [wide]);
});

test('a list at the limit is read whole from the checkout', async () => {
  const {github} = clientListing(GITHUB_LIMIT);
  const files = await completeCommitFiles(github, checkout).getCommitFiles(wide);
  assert.deepEqual(files.toSorted(), CHANGED.toSorted());
});

test("a merge commit's files are those it brings to its first parent", async () => {
  const {github} = clientListing(GITHUB_LIMIT);
  const files = await completeCommitFiles(github, checkout).getCommitFiles(merge);
  assert.deepEqual(files.toSorted(), CHANGED.toSorted());
});

test('a shallow checkout is refused', async () => {
  const {github} = clientListing(GITHUB_LIMIT);
  await assert.rejects(completeCommitFiles(github, shallow).getCommitFiles(merge), /whole history/);
});

test('a commit the checkout does not hold is refused', async () => {
  const {github} = clientListing(GITHUB_LIMIT);
  await assert.rejects(completeCommitFiles(github, checkout).getCommitFiles(UNKNOWN_SHA), new RegExp(UNKNOWN_SHA));
});

test("an error from GitHub's list propagates", async () => {
  const github = {
    getCommitFiles: async () => {
      throw new Error('boom');
    },
  };
  await assert.rejects(completeCommitFiles(github, checkout).getCommitFiles(wide), /boom/);
});

test("the manifests' client gives release-please a commit's whole file list", async t => {
  // GitHub's history of one direct push, whose files release-please asks for by commit.
  const history = {
    nodes: [{sha: wide, message: 'feat: many files', author: null, associatedPullRequests: {nodes: []}}],
    pageInfo: {hasNextPage: false, endCursor: null},
  };
  const answers = {
    '/graphql': {data: {repository: {ref: {target: {history}}}}},
    [`/repos/acme/widgets/commits/${wide}`]: {
      sha: wide,
      files: CHANGED.slice(0, GITHUB_LIMIT).map(filename => ({filename})),
    },
  };
  const server = http.createServer((req, res) => {
    const answer = answers[req.url];
    res.statusCode = answer ? 200 : 404;
    res.setHeader('content-type', 'application/json');
    res.end(JSON.stringify(answer ?? {message: `unexpected request ${req.url}`}));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const url = `http://127.0.0.1:${server.address().port}`;
  // The manifest's own files are not under test: the loader's client is what it is given.
  t.mock.method(Manifest, 'fromManifest', async github => github);

  const opts = {owner: 'acme', repo: 'widgets', token: 'secret', targetBranch: 'main', apiUrl: url, graphqlUrl: url};
  const github = await gitHubManifests(opts, checkout)();
  const commits = [];
  for await (const found of github.mergeCommitIterator('main', {backfillFiles: true})) commits.push(found);

  assert.equal(commits.length, 1);
  assert.deepEqual(commits[0].files.toSorted(), CHANGED.toSorted());
});
