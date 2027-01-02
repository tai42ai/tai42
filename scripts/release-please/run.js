#!/usr/bin/env node
// Mint releases with release-please: create the GitHub releases and tags for a
// merged release pull request, then open or update the release pull request.
//
//   node run.js --repo-url <owner/repo> --target-branch <branch>
//               [--token <token>] [--config-file <path>] [--manifest-file <path>]
//               [--api-url <url>] [--graphql-url <url>] [--dry-run]
//
// The token defaults to RELEASE_PLEASE_TOKEN; the API URLs to the runner's
// GITHUB_API_URL / GITHUB_GRAPHQL_URL, else github.com. Prints
//   {"releases": [{"tagName", "sha", "path"}], "prs": [{"number", "headBranchName"}]}
// With --dry-run nothing is written: the would-be releases and release pull
// requests are printed instead, each pull request with its title, branch and
// releaseData. Log lines go to stderr.
//
// The config's `python-workspace` plugin queries the ranges of this script's
// own checkout, which the release job checks out at the target branch. The files
// of a commit too large for GitHub to list whole are read from that checkout
// too, so it must hold the branch's whole history.

import { realpathSync } from 'node:fs';
import path from 'node:path';
import { parseArgs } from 'node:util';

import { GitHub, Manifest, setLogger } from 'release-please';

import { completeCommitFiles } from './commit-files.js';
import { graphqlBase, repositoryParts } from './github-options.js';
import { registerPythonWorkspace } from './python-workspace.js';
import { releaseVersion } from './release-version.js';
import { reportFailure } from './report-failure.js';

// The workspace checkout this script belongs to.
const WORKSPACE_ROOT = path.resolve(import.meta.dirname, '..', '..');

/** @type {(...args: unknown[]) => void} */
const toStderr = (...args) => {
  console.error(...args);
};

/** @type {import('release-please').Logger} */
const logger = {
  error: toStderr,
  warn: toStderr,
  info: toStderr,
  debug: toStderr,
  trace: () => undefined,
};

/**
 * What the releases are minted through: a release-please Manifest's calls and what is read of their results.
 *
 * @typedef {object} ReleaseManifest
 * @property {() => Promise<({tagName: string, sha: string, path: string} | undefined)[]>} createReleases
 * @property {() => Promise<({number: number, headBranchName: string} | undefined)[]>} createPullRequests
 * @property {() => Promise<{tag: {toString(): string}, sha: string, path: string}[]>} buildReleases
 * @property {() => Promise<PlannedPullRequest[]>} buildPullRequests
 */

/**
 * @typedef {object} PlannedPullRequest
 * @property {{toString(): string}} title
 * @property {string} headRefName
 * @property {{releaseData: {component?: string, version?: {toString(): string}}[]}} body
 */

/** @typedef {ReturnType<typeof options>} Options */

/** @param {string[]} argv */
function options(argv) {
  const { values } = parseArgs({
    args: argv,
    options: {
      'repo-url': { type: 'string' },
      'target-branch': { type: 'string' },
      token: { type: 'string' },
      'config-file': { type: 'string', default: 'release-please-config.json' },
      'manifest-file': { type: 'string', default: '.release-please-manifest.json' },
      'api-url': { type: 'string' },
      'graphql-url': { type: 'string' },
      'dry-run': { type: 'boolean', default: false },
    },
    strict: true,
  });
  if (!values['repo-url']) throw new Error('--repo-url <owner/repo> is required');
  const parts = repositoryParts(values['repo-url']);
  if (!parts) throw new Error(`--repo-url must be owner/repo, got ${values['repo-url']}`);
  if (!values['target-branch']) throw new Error('--target-branch is required');
  const token = values.token || process.env.RELEASE_PLEASE_TOKEN;
  if (!token) throw new Error('a token is required: --token or RELEASE_PLEASE_TOKEN');
  return {
    ...parts,
    token,
    targetBranch: values['target-branch'],
    configFile: values['config-file'],
    manifestFile: values['manifest-file'],
    apiUrl: values['api-url'] || process.env.GITHUB_API_URL || undefined,
    graphqlUrl: graphqlBase(values['graphql-url'] || process.env.GITHUB_GRAPHQL_URL),
    dryRun: values['dry-run'],
  };
}

/**
 * Returns a loader that reads a fresh Manifest from the target branch on each
 * call, over one GitHub client. `checkout` is a clone of the same repository.
 *
 * @param {Pick<Options, 'owner' | 'repo' | 'token' | 'targetBranch'> & Partial<Options>} opts
 * @param {string} [checkout]
 */
export function gitHubManifests(opts, checkout = WORKSPACE_ROOT) {
  /** @type {GitHub | undefined} */
  let github;
  return async () => {
    github ??= completeCommitFiles(
      await GitHub.create({
        owner: opts.owner,
        repo: opts.repo,
        token: opts.token,
        defaultBranch: opts.targetBranch,
        apiUrl: opts.apiUrl,
        graphqlUrl: opts.graphqlUrl,
        logger,
      }),
      checkout,
    );
    return Manifest.fromManifest(
      github,
      github.repository.defaultBranch,
      opts.configFile,
      opts.manifestFile,
    );
  };
}

/**
 * @param {string[]} argv
 * @param {(opts: Options) => () => Promise<ReleaseManifest>} [manifests]
 * @param {{write: (text: string) => unknown}} [out]
 */
export async function main(argv, manifests = gitHubManifests, out = process.stdout) {
  const opts = options(argv);
  registerPythonWorkspace({ root: WORKSPACE_ROOT });
  const load = manifests(opts);
  let result;
  if (opts.dryRun) {
    const releases = await (await load()).buildReleases();
    const prs = await (await load()).buildPullRequests();
    result = {
      releases: releases.map((release) => ({
        tagName: release.tag.toString(),
        sha: release.sha,
        path: release.path,
      })),
      prs: prs.map((pr) => ({
        title: pr.title.toString(),
        headBranchName: pr.headRefName,
        releaseData: pr.body.releaseData.map((data) => ({
          component: data.component,
          version: releaseVersion(data, data.component).toString(),
        })),
      })),
    };
  } else {
    // Releases before pull requests: a merged release pull request is tagged
    // before the next one is opened.
    const releases = (await (await load()).createReleases()).filter(
      (release) => release !== undefined,
    );
    const prs = (await (await load()).createPullRequests()).filter((pr) => pr !== undefined);
    result = {
      releases: releases.map((release) => ({
        tagName: release.tagName,
        sha: release.sha,
        path: release.path,
      })),
      prs: prs.map((pr) => ({ number: pr.number, headBranchName: pr.headBranchName })),
    };
  }
  out.write(`${JSON.stringify(result)}\n`);
}

if (process.argv[1] && realpathSync(process.argv[1]) === import.meta.filename) {
  setLogger(logger);
  await main(process.argv.slice(2)).catch(reportFailure);
}
