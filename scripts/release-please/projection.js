#!/usr/bin/env node
// What release-please would mint if a pull request were squash-merged.
//
// Reads one JSON request on stdin:
//   {"repo": <checkout path>, "repository": <owner/name>,
//    "tree": <ref of main with the pull request applied>, "base": <base sha>,
//    "pullRequest": {"number", "headline", "body", "prBody", "files"}}
// `headline` and `body` are the squash commit GitHub will write; `prBody` is the
// pull request's own body, where release-please reads BEGIN_COMMIT_OVERRIDE.
//
// release-please runs over the local clone: its commit history is the squash
// commit followed by `base` and its ancestors, every file it reads (config,
// manifest, version files) comes from `tree`, and its releases are the local
// release tags. Each commit of that history carries the pull request GitHub
// associates with it, read with GITHUB_TOKEN from GITHUB_GRAPHQL_URL (default
// github.com) and chosen the way release-please's GitHub client chooses it.
// Prints, for every package that has a version or that the pull request touches:
//   {"releasePlease": <version>, "paths": {<path>: {"component", "version"|null, "touched"}}}

import { setTimeout as sleep } from 'node:timers/promises';

import { GitHub, Manifest, setLogger, VERSION } from 'release-please';
import { buildStrategy } from 'release-please/build/src/factory.js';
import { GitHubApi } from 'release-please/build/src/github-api.js';
import { LocalGitHub } from 'release-please/build/src/local-github.js';
import {
  DEFAULT_RELEASE_PLEASE_MANIFEST,
  ROOT_PROJECT_PATH,
} from 'release-please/build/src/manifest.js';
import { CommitExclude } from 'release-please/build/src/util/commit-exclude.js';
import { CommitSplit } from 'release-please/build/src/util/commit-split.js';
import { TagName } from 'release-please/build/src/util/tag-name.js';

import { git } from './git.js';
import { graphqlBase, repositoryParts } from './github-options.js';
import { answerRequest } from './json-request.js';
import { registerPythonWorkspace } from './python-workspace.js';
import { releaseVersion } from './release-version.js';
import { warningsLogger as logger } from './warnings-logger.js';

// The pull request fields release-please's GitHub client reads per commit.
const PULL_REQUEST_FIELDS = `associatedPullRequests(first: 10) {
  nodes { number title baseRefName headRefName body mergeCommit { oid } labels(first: 10) { nodes { name } } }
}`;

// How often a GraphQL request GitHub does not answer is sent again.
const GRAPHQL_RETRIES = 5;

/**
 * A pull request as PULL_REQUEST_FIELDS reads it.
 *
 * @typedef {object} PullRequestNode
 * @property {number} number
 * @property {string} title
 * @property {string} baseRefName
 * @property {string} headRefName
 * @property {string} body
 * @property {{oid: string} | null} mergeCommit
 * @property {{nodes: {name: string}[]}} labels
 */

/** @typedef {{repository: Record<string, {associatedPullRequests: {nodes: PullRequestNode[]}} | null>}} PullRequestsAnswer */

/** @typedef {(page: Commit[]) => Promise<{commit: Commit, nodes: PullRequestNode[]}[]>} PullRequestLookup */

/** @typedef {import('release-please').Commit} Commit */
/** @typedef {import('release-please').ReleaserConfig} ReleaserConfig */

/**
 * @typedef {object} ProjectedPullRequest
 * @property {number} number
 * @property {string} headline
 * @property {string} body
 * @property {string} prBody
 * @property {string[]} files
 */

/**
 * GitHub's answer to a GraphQL request, sent again after a pause while GitHub
 * is a bad gateway or answers nothing.
 *
 * @param {GitHub} github
 * @param {Record<string, unknown>} request
 * @returns {Promise<PullRequestsAnswer>}
 */
async function graphqlAnswer(github, request) {
  const { graphql } = github.getGitHubApi().octokitAPIs;
  for (let retry = 0; retry <= GRAPHQL_RETRIES; retry += 1) {
    if (retry > 0) await sleep(1000 * 2 ** (retry - 1));
    try {
      const answer = await graphql(request);
      if (answer) return answer;
    } catch (error) {
      const badGateway = error instanceof Error && 'status' in error && error.status === 502;
      if (!badGateway || retry === GRAPHQL_RETRIES) throw error;
    }
  }
  throw new Error('release-label-check: GitHub returned no pull requests for the pending commits');
}

/**
 * Returns a lookup from a page of commits to each one's associated pull requests.
 *
 * @param {string} repository
 * @returns {Promise<PullRequestLookup>}
 */
async function gitHubPullRequests(repository) {
  const token = process.env.GITHUB_TOKEN;
  if (!token)
    throw new Error(
      'release-label-check: GITHUB_TOKEN is required to read the pending pull requests',
    );
  const parts = repositoryParts(repository || '');
  if (!parts)
    throw new Error(`release-label-check: repository must be owner/name, got ${repository}`);
  const { owner, repo } = parts;
  const github = await GitHub.create({
    owner,
    repo,
    token,
    defaultBranch: 'main',
    graphqlUrl: graphqlBase(process.env.GITHUB_GRAPHQL_URL),
    logger,
  });
  return async (page) => {
    const shas = page.map((commit) => commit.sha);
    const declared = shas.map((_, n) => `$c${n}: GitObjectID!`).join(', ');
    const fields = shas
      .map((_, n) => `c${n}: object(oid: $c${n}) { ... on Commit { ${PULL_REQUEST_FIELDS} } }`)
      .join('\n');
    const query = `query($owner: String!, $repo: String!, ${declared}) { repository(owner: $owner, name: $repo) { ${fields} } }`;
    const variables = Object.fromEntries(shas.map((sha, n) => [`c${n}`, sha]));
    const response = await graphqlAnswer(github, { query, owner, repo, ...variables });
    return page.map((commit, n) => {
      const object = response.repository[`c${n}`];
      if (!object) throw new Error(`release-label-check: commit ${commit.sha} is not on GitHub`);
      return { commit, nodes: object.associatedPullRequests.nodes };
    });
  };
}

/**
 * The page's commits, each with the pull request release-please attaches to it:
 * the one that merged it as a single merge commit within the page, else the
 * first associated one.
 *
 * @param {Commit[]} page
 * @param {PullRequestLookup} pullRequests
 * @returns {Promise<Commit[]>}
 */
async function attachPullRequests(page, pullRequests) {
  const associated = await pullRequests(page);
  /** @type {Map<string, number>} */
  const mergeCommitCount = new Map();
  for (const { mergeCommit } of associated.flatMap(({ nodes }) => nodes)) {
    if (mergeCommit)
      mergeCommitCount.set(mergeCommit.oid, (mergeCommitCount.get(mergeCommit.oid) ?? 0) + 1);
  }
  return associated.map(({ commit, nodes }) => {
    const merged = nodes.find(
      (pr) => pr.mergeCommit?.oid === commit.sha && mergeCommitCount.get(commit.sha) === 1,
    );
    const pr = merged ?? nodes[0];
    const { pullRequest: _localGuess, ...attached } = commit;
    if (!pr) return attached;
    return {
      ...attached,
      pullRequest: {
        sha: commit.sha,
        number: pr.number,
        baseBranchName: pr.baseRefName,
        headBranchName: pr.headRefName,
        mergeCommitOid: pr.mergeCommit?.oid,
        title: pr.title,
        body: pr.body,
        labels: pr.labels.nodes.map((node) => node.name),
        files: commit.files ?? [],
      },
    };
  });
}

class ProjectionScm extends LocalGitHub {
  /**
   * @param {GitHubApi} api the GitHub the clone stands in for, never asked
   * @param {string} repoDir
   * @param {string} base
   * @param {Commit} squashCommit
   * @param {PullRequestLookup} pullRequests
   */
  constructor(api, repoDir, base, squashCommit, pullRequests) {
    super(api.repository, api, repoDir, { logger });
    this.repoDir = repoDir;
    this.base = base;
    this.squashCommit = squashCommit;
    this.pullRequests = pullRequests;
  }

  /**
   * The release tags stand in for GitHub releases, newest first as GitHub lists
   * them; a tag has neither the id nor the page of a release.
   *
   * @override
   * @param {import('release-please/build/src/scm.js').ScmReleaseIteratorOptions} [options]
   */
  async *releaseIterator(options) {
    const tags = await git(
      this.repoDir,
      'for-each-ref',
      '--sort=-creatordate',
      'refs/tags',
      '--format=%(refname:short)|%(objectname)|%(*objectname)',
    );
    const limit = options?.maxResults || Number.MAX_SAFE_INTEGER;
    let count = 0;
    for (const line of tags.split('\n')) {
      if (!line || count >= limit) continue;
      const [name, objectSha, commitSha] = line.split('|');
      const sha = commitSha || objectSha;
      if (!name || !sha)
        throw new Error(`release-label-check: git printed no release tag: ${line}`);
      count += 1;
      yield { id: 0, url: '', name, tagName: name, sha, notes: '' };
    }
  }

  /**
   * `tree` is the merge commit, whose history also holds the pull request's own
   * unsquashed commits; release-please must see the squash commit on top of base.
   * Base's commits are read in release-please's pages, each with its pull requests.
   *
   * @override
   * @param {string} _target
   * @param {import('release-please/build/src/scm.js').ScmCommitIteratorOptions} [options]
   */
  async *mergeCommitIterator(_target, options) {
    yield this.squashCommit;
    const size = options?.batchSize || 10;
    /** @type {Commit[]} */
    let page = [];
    for await (const commit of super.mergeCommitIterator(this.base, options)) {
      page.push(commit);
      if (page.length === size) {
        yield* await attachPullRequests(page, this.pullRequests);
        page = [];
      }
    }
    if (page.length) yield* await attachPullRequests(page, this.pullRequests);
  }
}

/**
 * @param {ProjectedPullRequest} pullRequest
 * @param {string} base
 * @returns {Commit}
 */
function squashCommit({ number, headline, body, prBody, files }, base) {
  return {
    sha: 'pull-request',
    message: body ? `${headline}\n\n${body}` : headline,
    files,
    pullRequest: {
      sha: 'pull-request',
      number,
      title: headline,
      body: prBody,
      labels: [],
      files,
      baseBranchName: base,
      headBranchName: '',
    },
  };
}

/**
 * The component of each package, as release-please names it in the package's tags.
 *
 * @param {Manifest} manifest
 * @param {ProjectionScm} scm
 * @param {string} tree
 */
async function packageComponents(manifest, scm, tree) {
  /** @type {Map<string, string | undefined>} */
  const components = new Map();
  for (const [path, config] of Object.entries(manifest.repositoryConfig)) {
    const strategy = await buildStrategy({ ...config, github: scm, path, targetBranch: tree });
    components.set(path, await strategy.getComponent());
  }
  return components;
}

/**
 * A version released before this pull request without its tag would put
 * release-please in bootstrap mode, counting every commit in its search window.
 * A package the pull request adds to the manifest has no release yet. A package
 * whose config skips its GitHub release may be released by the root package's tag.
 *
 * @param {Manifest} manifest
 * @param {Map<string, string | undefined>} components
 * @param {ProjectionScm} scm
 * @param {Record<string, string>} baseVersions
 */
async function requireReleaseTags(manifest, components, scm, baseVersions) {
  const tags = new Set();
  for await (const tag of scm.tagIterator()) tags.add(tag.name);
  const root = manifest.repositoryConfig[ROOT_PROJECT_PATH];
  for (const [path, config] of Object.entries(manifest.repositoryConfig)) {
    const version = manifest.releasedVersions[path];
    if (!version || version.toString() === '0.0.0' || !(path in baseVersions)) continue;
    /** @type {(owner: string, settings: ReleaserConfig) => string} */
    const tagOf = (owner, settings) =>
      new TagName(
        version,
        components.get(owner),
        settings.tagSeparator,
        settings.includeVInTag,
      ).toString();
    const tag = tagOf(path, config);
    if (tags.has(tag)) continue;
    if (root && config.skipGithubRelease && tags.has(tagOf(ROOT_PROJECT_PATH, root))) continue;
    throw new Error(
      `release-label-check: ${path} is at ${version} in the manifest but no tag ${tag} exists; ` +
        'the projection has no baseline',
    );
  }
}

/** @param {{repo: string, repository: string, tree: string, base: string, pullRequest: ProjectedPullRequest}} request */
async function project({ repo, repository, tree, base, pullRequest }) {
  setLogger(logger);
  // `tree` is the checkout at `repo`, so the config's `python-workspace` plugin
  // queries the ranges of the tree being projected.
  registerPythonWorkspace({ root: repo });
  const commit = squashCommit(pullRequest, base);
  const pullRequests = await gitHubPullRequests(repository);
  const api = await GitHubApi.create({ owner: 'local', repo: 'projection', defaultBranch: tree });
  const scm = new ProjectionScm(api, repo, base, commit, pullRequests);
  const manifest = await Manifest.fromManifest(scm, tree, undefined, undefined, { logger });
  const components = await packageComponents(manifest, scm, tree);
  /** @type {Record<string, string>} */
  const baseVersions = await scm.getFileJson(DEFAULT_RELEASE_PLEASE_MANIFEST, base);
  await requireReleaseTags(manifest, components, scm, baseVersions);

  /** @type {Map<string | undefined, string>} */
  const versions = new Map();
  for (const pr of await manifest.buildPullRequests()) {
    for (const release of pr.body.releaseData) {
      versions.set(release.component, releaseVersion(release, release.component).toString());
    }
  }

  const config = manifest.repositoryConfig;
  const packagePaths = Object.keys(config);
  const split = new CommitSplit({ includeEmpty: true, packagePaths }).split([commit]);
  const perPath = Object.fromEntries(packagePaths.map((path) => [path, split[path] ?? []]));
  const kept = new CommitExclude(config).excludeCommits(perPath);

  /** @type {Record<string, {component: string | undefined, version: string | null, touched: boolean}>} */
  const paths = {};
  for (const [path, component] of components) {
    const version = versions.get(component) ?? null;
    const touched = Boolean(kept[path]?.length);
    if (version || touched) paths[path] = { component, version, touched };
  }
  return { releasePlease: VERSION, paths };
}

await answerRequest(project);
