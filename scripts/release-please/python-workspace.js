// The `python-workspace` release-please plugin: a release that moves a
// workspace member's version also releases every member whose derived
// first-party ranges or `contract:` pins that version moves.
//
// The range rule lives in scripts/range_sync.py alone; this plugin asks it,
// through `range_sync.py --query`, which release units' ranges the candidate
// versions move, and adds each one not already in the release as a forced release (a
// patch bump with no commits, release-please's default for a release without
// commits). A patch bump never moves a derived range (the floor is
// major.minor), so the query settles after one round; it is asked again with
// the forced versions until it names no new unit, so a versioning strategy
// that bumps further is carried too. The plugin writes no range: the release
// pull request's follow-up commit runs `range_sync.py`, which writes the same
// ranges the query reported. Each such release's notes list the ranges it
// carries.
//
// The query reads the workspace checkout at `root` (Python 3.11+ as `python3`
// on PATH), which is the tree release-please builds the release from: the
// target branch's checkout for a release run, the projected tree for the
// release-label check.

import { spawn } from 'node:child_process';
import path from 'node:path';

import { registerPlugin } from 'release-please';
import { DEFAULT_COMPONENT_NAME } from 'release-please/build/src/manifest.js';
import {
  appendDependenciesSectionToChangelog,
  WorkspacePlugin,
} from 'release-please/build/src/plugins/workspace.js';
import { Changelog } from 'release-please/build/src/updaters/changelog.js';
import { Version } from 'release-please/build/src/version.js';

import { releaseVersion } from './release-version.js';

const PLUGIN_TYPE = 'python-workspace';

/** @typedef {import('release-please/build/src/manifest.js').CandidateReleasePullRequest} Candidate */
/** @typedef {import('release-please').Strategy} Strategy */
/** @typedef {import('release-please/build/src/release.js').Release} Release */
/** @typedef {import('release-please/build/src/version.js').VersionsMap} VersionsMap */

/**
 * A release unit and the version it is at.
 *
 * @typedef {{name: string, path: string, version: string}} WorkspacePackage
 */

/** @typedef {{file: string, from: string, to: string}} RangeChange */

/**
 * Maps candidate versions ({<unit path>: <version>}) to the units whose ranges they move.
 *
 * @typedef {(versions: Record<string, string>) => Promise<{path: string, changes: RangeChange[]}[]>} RangeQuery
 */

/**
 * Runs `range_sync.py --query` over the checkout at `root` with the candidate
 * versions on stdin; resolves to its `members` list.
 *
 * @param {string} root
 * @returns {RangeQuery}
 */
function rangeSyncQuery(root) {
  const script = path.join(root, 'scripts', 'range_sync.py');
  return (versions) =>
    new Promise((resolve, reject) => {
      const child = spawn('python3', [script, '--query', '--root', root], {
        stdio: ['pipe', 'pipe', 'pipe'],
      });
      /** @type {Buffer[]} */
      const stdout = [];
      /** @type {Buffer[]} */
      const stderr = [];
      child.stdout.on('data', (chunk) => stdout.push(chunk));
      child.stderr.on('data', (chunk) => stderr.push(chunk));
      child.on('error', reject);
      child.on('close', (code) => {
        if (code !== 0) {
          reject(
            new Error(
              `${PLUGIN_TYPE}: range_sync.py --query exited ${code}:\n${Buffer.concat(stderr)}`,
            ),
          );
          return;
        }
        try {
          resolve(JSON.parse(Buffer.concat(stdout).toString('utf8')).members);
        } catch (error) {
          const reason = error instanceof Error ? error.message : String(error);
          reject(
            new Error(`${PLUGIN_TYPE}: range_sync.py --query printed no JSON result: ${reason}`),
          );
        }
      });
      child.stdin.end(JSON.stringify(versions));
    });
}

/**
 * The release-notes lines for one unit's range changes.
 *
 * @param {RangeChange[]} changes
 */
function rangeNotes(changes) {
  return changes
    .map((change) => `* ${change.file}: \`${change.from}\` → \`${change.to}\``)
    .join('\n');
}

/**
 * The package at `unitPath`, at `version`.
 *
 * @param {string} unitPath
 * @param {Strategy} strategy
 * @param {Version} version
 * @returns {Promise<WorkspacePackage>}
 */
async function packageAt(unitPath, strategy, version) {
  const name = (await strategy.getComponent()) ?? DEFAULT_COMPONENT_NAME;
  return { name, path: unitPath, version: version.toString() };
}

/** @extends {WorkspacePlugin<WorkspacePackage>} */
export class PythonWorkspace extends WorkspacePlugin {
  /**
   * `options.query` defaults to `range_sync.py --query` over `options.root`.
   *
   * @param {import('release-please/build/src/scm.js').Scm} github
   * @param {string} targetBranch
   * @param {import('release-please/build/src/manifest.js').RepositoryConfig} repositoryConfig
   * @param {import('release-please/build/src/plugins/workspace.js').WorkspacePluginOptions & {root?: string, query?: RangeQuery}} [options]
   */
  constructor(github, targetBranch, repositoryConfig, options = {}) {
    super(github, targetBranch, repositoryConfig, options);
    const query = options.query ?? (options.root && rangeSyncQuery(options.root));
    if (!query) throw new Error(`${PLUGIN_TYPE}: a workspace root is required`);
    this.query = query;
    /** @type {Record<string, Strategy>} */
    this.strategiesByPath = {};
    /** @type {Record<string, Release>} */
    this.releasesByPath = {};
    /** @type {Map<string, RangeChange[]>} */
    this.rangeChanges = new Map();
  }

  /**
   * @override
   * @param {Record<string, Strategy>} strategiesByPath
   * @param {Record<string, import('release-please').Commit[]>} _commitsByPath
   * @param {Record<string, Release>} releasesByPath
   */
  async preconfigure(strategiesByPath, _commitsByPath, releasesByPath) {
    this.strategiesByPath = strategiesByPath;
    this.releasesByPath = releasesByPath;
    return strategiesByPath;
  }

  /**
   * Every package of the manifest but a node one is a workspace release unit; a node
   * package carries no first-party range or contract pin, and range_sync.py refuses its path.
   *
   * @override
   * @param {Candidate} candidate
   */
  inScope(candidate) {
    return candidate.config.releaseType !== 'node';
  }

  /**
   * @override
   * @param {WorkspacePackage} pkg
   */
  packageNameFromPackage(pkg) {
    return pkg.name;
  }

  /**
   * @override
   * @param {WorkspacePackage} pkg
   */
  pathFromPackage(pkg) {
    return pkg.path;
  }

  /**
   * The strategy and the config of the package at `unitPath`.
   *
   * @param {string} unitPath
   */
  unitAt(unitPath) {
    const strategy = this.strategiesByPath[unitPath];
    const config = this.repositoryConfig[unitPath];
    if (!strategy || !config) {
      throw new Error(`${PLUGIN_TYPE}: ${unitPath} is not a package of the release-please config`);
    }
    return { strategy, config };
  }

  /**
   * A unit the release carries for its ranges alone, at its latest release.
   *
   * @param {string} unitPath
   */
  async releasedPackageAt(unitPath) {
    const { strategy } = this.unitAt(unitPath);
    const latestRelease = this.releasesByPath[unitPath];
    if (!latestRelease) {
      throw new Error(`${PLUGIN_TYPE}: ${unitPath} has moved ranges but no release to bump from`);
    }
    return packageAt(unitPath, strategy, latestRelease.tag.version);
  }

  /**
   * The candidates' packages plus every unit whose ranges the query says their
   * versions move, asked again with each forced version until no new unit appears.
   *
   * @override
   * @param {Candidate[]} candidates
   */
  async buildAllPackages(candidates) {
    /** @type {Record<string, Candidate>} */
    const candidatesByPackage = {};
    /** @type {Map<string, WorkspacePackage>} */
    const packagesByPath = new Map();
    /** @type {VersionsMap} */
    const versions = new Map();
    for (const candidate of candidates) {
      const version = releaseVersion(candidate.pullRequest, candidate.path);
      const pkg = await packageAt(candidate.path, this.unitAt(candidate.path).strategy, version);
      packagesByPath.set(candidate.path, pkg);
      candidatesByPackage[pkg.name] = candidate;
      versions.set(candidate.path, version);
    }
    for (;;) {
      const members = await this.query(
        Object.fromEntries([...versions].map(([unit, v]) => [unit, v.toString()])),
      );
      this.rangeChanges = new Map(members.map((member) => [member.path, member.changes]));
      const added = members.filter((member) => !versions.has(member.path));
      if (!added.length) break;
      for (const member of added) {
        const pkg = await this.releasedPackageAt(member.path);
        this.logger.info(
          `${PLUGIN_TYPE}: ${member.path} has ranges this release moves; releasing it too`,
        );
        packagesByPath.set(member.path, pkg);
        versions.set(member.path, this.bumpVersion(pkg));
      }
    }
    return { allPackages: [...packagesByPath.values()], candidatesByPackage };
  }

  /**
   * @override
   * @param {WorkspacePackage} pkg
   */
  bumpVersion(pkg) {
    return this.unitAt(pkg.path).strategy.versioningStrategy.bump(Version.parse(pkg.version), []);
  }

  /**
   * The release set is the candidates plus the query's units, so the graph
   * carries no edges and every package in it is released.
   *
   * @override
   * @param {WorkspacePackage[]} allPackages
   */
  async buildGraph(allPackages) {
    return new Map(allPackages.map((pkg) => [pkg.name, { deps: [], value: pkg }]));
  }

  /**
   * @override
   * @param {import('release-please/build/src/plugins/workspace.js').DependencyGraph<WorkspacePackage>} graph
   * @param {Record<string, Candidate>} _candidatesByPackage
   */
  packageNamesToUpdate(graph, _candidatesByPackage) {
    return [...graph.keys()];
  }

  /**
   * @override
   * @param {Candidate} existingCandidate
   * @param {WorkspacePackage} pkg
   * @param {VersionsMap} _updatedVersions
   */
  updateCandidate(existingCandidate, pkg, _updatedVersions) {
    const changes = this.rangeChanges.get(pkg.path);
    if (!changes) return existingCandidate;
    const notes = rangeNotes(changes);
    const { pullRequest } = existingCandidate;
    for (const update of pullRequest.updates) {
      if (update.updater instanceof Changelog) {
        update.updater.changelogEntry = appendDependenciesSectionToChangelog(
          update.updater.changelogEntry,
          notes,
          this.logger,
        );
      }
    }
    const { releaseData } = pullRequest.body;
    const [release] = releaseData;
    if (release) {
      release.notes = appendDependenciesSectionToChangelog(release.notes, notes, this.logger);
    } else {
      releaseData.push({
        component: pkg.name,
        version: pullRequest.version,
        notes: appendDependenciesSectionToChangelog('', notes, this.logger),
      });
    }
    return existingCandidate;
  }

  /**
   * @override
   * @param {WorkspacePackage} pkg
   * @param {VersionsMap} updatedVersions
   */
  async newCandidate(pkg, updatedVersions) {
    const newVersion = updatedVersions.get(pkg.name);
    if (!newVersion) throw new Error(`${PLUGIN_TYPE}: no forced version for ${pkg.name}`);
    const { strategy, config } = this.unitAt(pkg.path);
    // The package's own draft setting, so a forced release keeps the merged
    // release pull request a draft when the config asks for one.
    const draft = config.draftPullRequest ?? false;
    const pullRequest = await strategy.buildReleasePullRequest(
      [],
      this.releasesByPath[pkg.path],
      draft,
      [],
      { newVersion },
    );
    if (!pullRequest)
      throw new Error(`${PLUGIN_TYPE}: release-please built no release for ${pkg.path}`);
    return this.updateCandidate({ path: pkg.path, pullRequest, config }, pkg, updatedVersions);
  }

  /**
   * @override
   * @param {Candidate[]} candidates
   * @param {VersionsMap} _updatedVersions
   */
  postProcessCandidates(candidates, _updatedVersions) {
    return candidates;
  }
}

/**
 * Registers the plugin with release-please for the workspace checkout at
 * `root`; called before a Manifest reads a config that names it. `query`
 * replaces `range_sync.py --query` (the tests' stub).
 *
 * @param {{root: string, query?: RangeQuery}} workspace
 */
export function registerPythonWorkspace({ root, query }) {
  registerPlugin(PLUGIN_TYPE, (options) => {
    /** @type {Partial<import('release-please/build/src/manifest.js').WorkspacePluginConfig>} */
    const config = typeof options.type === 'object' ? options.type : {};
    return new PythonWorkspace(options.github, options.targetBranch, options.repositoryConfig, {
      ...options,
      ...config,
      root,
      query,
      merge: config.merge ?? !options.separatePullRequests,
    });
  });
}
