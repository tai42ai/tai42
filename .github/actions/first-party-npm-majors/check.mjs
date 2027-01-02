#!/usr/bin/env node
// Fail when a first-party scoped npm dependency is a full major version behind
// its latest published release. Smaller steps (minors, patches) stay quiet: the
// update bot owns those. This closes the hole the bot leaves open — a major
// bump it does not raise that then sits ignored.
//
// Scanned: every package.json under the root (recursively, excluding
// node_modules/dist/.git), across dependencies/devDependencies/
// peerDependencies, for a dependency whose name matches the configured scope.
// A dependency pinned to an internal source (workspace:/link:/file:/portal:)
// is not a registry pin and is skipped. For a registry range the HIGHEST major
// line the range can install is compared to the latest published major line: a
// range that cannot reach the latest major fails.
//
// 0.x versions follow npm caret semantics — the "major" line is 0.MINOR, so a
// 0.1 -> 0.2 jump is a major step. The major line is therefore a [a, b] key:
// a version with major >= 1 keys as [major, 0]; a 0.x version keys as
// [0, minor]. Keys compare lexicographically, so any 0.x sorts below any >= 1.
//
// Errors raise loudly (non-zero exit, a clear message); a registry/network
// failure or an unreadable range is never a silent pass.
//
// Exit codes: 0 = every matching pin is current (or none found: skip);
// 1 = at least one pin is a full major behind; 2 = an operational error.

import console from 'node:console';
import { readdir, readFile } from 'node:fs/promises';
import { join, relative } from 'node:path';
import process from 'node:process';
import { pathToFileURL } from 'node:url';

/** @typedef {[number, number]} MajorKey */
/** @typedef {{ name: string, spec: string }} Pin */
/** @typedef {Pin & { file: string }} FilePin */
/** @typedef {{ ok: boolean, status: number, json: () => Promise<unknown> }} RegistryResponse */
/** @typedef {(url: string) => Promise<RegistryResponse>} FetchImpl */

const DEFAULT_SCOPE = '@tai42';
const DEFAULT_REGISTRY = 'https://registry.npmjs.org';
const DEP_FIELDS = ['dependencies', 'devDependencies', 'peerDependencies'];
const INTERNAL_PREFIXES = ['workspace:', 'link:', 'file:', 'portal:'];
const SKIP_DIRS = new Set(['node_modules', 'dist', '.git']);
const WILDCARDS = new Set(['x', 'X', '*']);

/** @type {ReadonlyMap<string, 'root' | 'scope' | 'registry'>} */
const FLAGS = new Map([
  ['--root', 'root'],
  ['--scope', 'scope'],
  ['--registry', 'registry'],
]);

/**
 * @param {unknown} value
 * @returns {value is Record<string, unknown>}
 */
function isRecord(value) {
  return typeof value === 'object' && value !== null;
}

/** @param {unknown} err */
function messageOf(err) {
  return err instanceof Error ? err.message : String(err);
}

/** @param {number} value */
function isVersionNumber(value) {
  return Number.isInteger(value) && value >= 0;
}

/**
 * The major and minor text of a version, its prerelease and build parts cut.
 *
 * @param {string} version
 */
function majorAndMinor(version) {
  const [major = '', minor] = version.replace(/[+-].*$/s, '').split('.');
  return { major, minor };
}

/**
 * The major-line key of a published version: [major, 0] for major >= 1, else
 * [0, minor] so npm's 0.x caret semantics (0.MINOR is the major line) hold and
 * every 0.x sorts below every >= 1 release.
 *
 * @param {string} version
 * @returns {MajorKey}
 */
export function versionKey(version) {
  const parts = majorAndMinor(version.trim());
  const major = Number(parts.major);
  const minor = Number(parts.minor ?? '0');
  if (!isVersionNumber(major) || !isVersionNumber(minor)) {
    throw new Error(`cannot parse published version "${version}"`);
  }
  return major >= 1 ? [major, 0] : [0, minor];
}

/**
 * The HIGHEST major-line key a range can install. A caret/tilde/exact/x-range
 * stays on one major line (for 0.x, one 0.MINOR line), so its ceiling is that
 * line's key; an unbounded range (*, x, empty, latest) returns [Infinity, Infinity]
 * so it is never judged behind. An unreadable or multi-comparator range raises
 * loudly rather than guessing a verdict.
 *
 * @param {string} range
 * @returns {MajorKey}
 */
export function rangeCeilingKey(range) {
  const trimmed = range.trim();
  if (trimmed === 'latest') {
    return [Infinity, Infinity];
  }
  if (/\|\||[<>\s]/.test(trimmed)) {
    throw new Error(
      `unsupported version range "${range}" — only exact, ^, ~ and x-ranges are evaluated`,
    );
  }
  const parts = majorAndMinor(trimmed.replace(/^[\^~=]?[vV]?/, ''));
  if (parts.major === '' || WILDCARDS.has(parts.major)) {
    return [Infinity, Infinity];
  }
  const major = Number(parts.major);
  if (!isVersionNumber(major)) {
    throw new Error(`unsupported version range "${range}" — cannot read a major version`);
  }
  // A range on major >= 1 (^, ~, exact, or an x-range such as 19 / 19.x) stays
  // within that major, so the minor never changes its major line.
  if (major >= 1) {
    return [major, 0];
  }
  if (parts.minor === undefined || WILDCARDS.has(parts.minor)) {
    // 0.x / 0 — any 0.MINOR line up to < 1.0.0, so the ceiling is unbounded
    // within major 0.
    return [0, Infinity];
  }
  const minor = Number(parts.minor);
  if (!isVersionNumber(minor)) {
    throw new Error(`unsupported version range "${range}" — cannot read a minor version`);
  }
  return [0, minor];
}

/**
 * @param {MajorKey} x
 * @param {MajorKey} y
 */
export function compareKeys(x, y) {
  if (x[0] !== y[0]) {
    return x[0] < y[0] ? -1 : 1;
  }
  if (x[1] !== y[1]) {
    return x[1] < y[1] ? -1 : 1;
  }
  return 0;
}

/** @param {string} root */
export async function collectPackageJsonFiles(root) {
  /** @type {string[]} */
  const found = [];
  /** @param {string} dir */
  async function walk(dir) {
    const entries = await readdir(dir, { withFileTypes: true });
    for (const entry of entries) {
      if (entry.isDirectory()) {
        if (SKIP_DIRS.has(entry.name)) {
          continue;
        }
        await walk(join(dir, entry.name));
      } else if (entry.isFile() && entry.name === 'package.json') {
        found.push(join(dir, entry.name));
      }
    }
  }
  await walk(root);
  found.sort();
  return found;
}

/**
 * @param {string} file
 * @returns {Promise<unknown>}
 */
async function readManifest(file) {
  const raw = await readFile(file, 'utf8');
  /** @type {unknown} */
  let manifest;
  try {
    manifest = JSON.parse(raw);
  } catch (err) {
    throw new Error(`cannot parse ${file}: ${messageOf(err)}`, { cause: err });
  }
  if (manifest === null) {
    throw new Error(`cannot read dependencies of ${file}: it holds null`);
  }
  return manifest;
}

/**
 * @param {unknown} manifest
 * @param {string} scope
 */
function scopedPins(manifest, scope) {
  /** @type {Pin[]} */
  const pins = [];
  if (!isRecord(manifest)) {
    return pins;
  }
  for (const field of DEP_FIELDS) {
    const deps = manifest[field];
    if (!isRecord(deps)) {
      continue;
    }
    for (const [name, spec] of Object.entries(deps)) {
      if (name === scope || name.startsWith(`${scope}/`)) {
        pins.push({ name, spec: String(spec) });
      }
    }
  }
  return pins;
}

/**
 * @param {string} root
 * @param {string} scope
 */
async function collectRegistryPins(root, scope) {
  /** @type {FilePin[]} */
  const pins = [];
  for (const file of await collectPackageJsonFiles(root)) {
    for (const pin of scopedPins(await readManifest(file), scope)) {
      pins.push({ file: relative(root, file) || 'package.json', ...pin });
    }
  }
  return pins.filter((pin) => !INTERNAL_PREFIXES.some((prefix) => pin.spec.startsWith(prefix)));
}

/**
 * @param {string} registry
 * @param {string} name
 * @param {FetchImpl} fetchImpl
 */
async function latestVersion(registry, name, fetchImpl) {
  const base = registry.replace(/\/+$/, '');
  const url = `${base}/${name.replace('/', '%2f')}`;
  /** @type {RegistryResponse} */
  let response;
  try {
    response = await fetchImpl(url);
  } catch (err) {
    throw new Error(`registry request for ${name} failed: ${messageOf(err)}`, { cause: err });
  }
  if (!response.ok) {
    throw new Error(`registry request for ${name} returned HTTP ${String(response.status)}`);
  }
  /** @type {unknown} */
  let body;
  try {
    body = await response.json();
  } catch (err) {
    throw new Error(`registry response for ${name} was not JSON: ${messageOf(err)}`, {
      cause: err,
    });
  }
  const distTags = isRecord(body) ? body['dist-tags'] : undefined;
  const latest = isRecord(distTags) ? distTags.latest : undefined;
  if (typeof latest !== 'string' || latest === '') {
    throw new Error(`registry response for ${name} has no dist-tags.latest`);
  }
  return latest;
}

/**
 * The pins whose range cannot reach the latest major line, each with that release.
 *
 * @param {FilePin[]} pins
 * @param {string} registry
 * @param {FetchImpl} fetchImpl
 */
async function pinsBehind(pins, registry, fetchImpl) {
  /** @type {Map<string, string>} */
  const latestByName = new Map();
  const behind = [];
  for (const pin of pins) {
    const ceiling = rangeCeilingKey(pin.spec);
    const latest =
      latestByName.get(pin.name) ?? (await latestVersion(registry, pin.name, fetchImpl));
    latestByName.set(pin.name, latest);
    if (compareKeys(ceiling, versionKey(latest)) < 0) {
      behind.push({ ...pin, latest });
    }
  }
  return behind;
}

/**
 * @param {object} [options]
 * @param {string} [options.root]
 * @param {string} [options.scope]
 * @param {string} [options.registry]
 * @param {FetchImpl} [options.fetchImpl]
 * @param {(message: string) => void} [options.log]
 * @param {(message: string) => void} [options.errorLog]
 */
export async function run({
  root = '.',
  scope = DEFAULT_SCOPE,
  registry = DEFAULT_REGISTRY,
  fetchImpl = globalThis.fetch,
  log = console.log,
  errorLog = console.error,
} = {}) {
  const pins = await collectRegistryPins(root, scope);
  if (pins.length === 0) {
    log(`first-party npm majors: no ${scope} registry dependencies found under ${root}, skipping`);
    return 0;
  }

  const behind = await pinsBehind(pins, registry, fetchImpl);
  if (behind.length > 0) {
    errorLog(
      `first-party npm majors: ${String(behind.length)} dependency(ies) a full major behind the latest published release:`,
    );
    for (const entry of behind) {
      errorLog(`  ${entry.file}  ${entry.name} ${entry.spec} -> latest ${entry.latest}`);
    }
    errorLog(
      'A major bump the update bot does not raise is sitting ignored; upgrade the pin(s) above.',
    );
    return 1;
  }

  log(
    `first-party npm majors: all ${String(pins.length)} ${scope} registry dependency(ies) are current on their major line.`,
  );
  return 0;
}

/** @param {string[]} argv */
function parseArgs(argv) {
  const opts = { root: '.', scope: DEFAULT_SCOPE, registry: DEFAULT_REGISTRY };
  const words = argv.values();
  for (const flag of words) {
    const option = FLAGS.get(flag);
    if (option === undefined) {
      throw new Error(`unknown argument: ${flag}`);
    }
    const { value } = words.next();
    if (value === undefined) {
      throw new Error(`missing value for ${flag}`);
    }
    opts[option] = value;
  }
  return opts;
}

const isMain = import.meta.url === pathToFileURL(process.argv[1] ?? '').href;
if (isMain) {
  try {
    process.exit(await run(parseArgs(process.argv.slice(2))));
  } catch (err) {
    console.error(`first-party npm majors: ${messageOf(err)}`);
    process.exit(2);
  }
}
