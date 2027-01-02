#!/usr/bin/env node
// The head branch names release-please opens its release pull request from,
// for the release-please config at a commit.
//
// Reads one JSON request on stdin: {"repo": <checkout path>, "base": <sha>,
// "baseBranch": <the release pull request's target branch>}. Prints
// {"branches": [<name>]}.
//
// Release-please merges every package into one pull request on its default
// branch unless it opens separate ones (`separate-pull-requests`, globally or on
// a package, or a config with a single package); separate pull requests are
// refused, since the release-label check gates the combined one.

import { Manifest, registerPlugin, setLogger } from 'release-please';
import { GitHubApi } from 'release-please/build/src/github-api.js';
import { LocalGitHub } from 'release-please/build/src/local-github.js';
import { ManifestPlugin } from 'release-please/build/src/plugin.js';
import { BranchName } from 'release-please/build/src/util/branch-name.js';

import { answerRequest } from './json-request.js';
import { warningsLogger as logger } from './warnings-logger.js';

const PLUGIN_TYPE = 'separate-pull-requests-reader';

// Changes no release: a Manifest tells the builder of each of its plugins
// whether it opens separate pull requests.
class SeparatePullRequestsReader extends ManifestPlugin {}

/**
 * The config at `base`, and whether release-please opens separate pull requests for it.
 *
 * @param {string} repo
 * @param {string} base
 */
async function readConfig(repo, base) {
  const api = await GitHubApi.create({ owner: 'local', repo: 'projection', defaultBranch: base });
  const scm = new LocalGitHub(api.repository, api, repo, { logger });
  let separatePullRequests = false;
  registerPlugin(PLUGIN_TYPE, (options) => {
    separatePullRequests = Boolean(options.separatePullRequests);
    return new SeparatePullRequestsReader(
      options.github,
      options.targetBranch,
      options.repositoryConfig,
      logger,
    );
  });
  // The reader stands in for the config's own plugins, which reading branch names does not run.
  const { repositoryConfig } = await Manifest.fromManifest(scm, base, undefined, undefined, {
    logger,
    plugins: [PLUGIN_TYPE],
  });
  return { repositoryConfig, separatePullRequests };
}

/** @param {{repo: string, base: string, baseBranch: string}} request */
async function trainBranches({ repo, base, baseBranch }) {
  if (!baseBranch) throw new Error('release-label-check: baseBranch is required');
  setLogger(logger);
  const { repositoryConfig, separatePullRequests } = await readConfig(repo, base);
  const separate = Object.entries(repositoryConfig)
    .filter(([, config]) => config.separatePullRequests)
    .map(([path]) => path);
  if (separatePullRequests || separate.length) {
    const which = separate.length ? ` (${separate.join(', ')})` : '';
    throw new Error(
      `release-label-check: the release-please config opens separate release pull requests${which}; ` +
        'this check gates the one combined release pull request only',
    );
  }
  return { branches: [BranchName.ofTargetBranch(baseBranch).toString()] };
}

await answerRequest(trainBranches);
