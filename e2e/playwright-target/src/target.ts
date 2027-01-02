/**
 * The e2e target: a running stack a suite drives instead of building one.
 *
 * `TAI_E2E_TARGET` names it: a bare origin (`https://stack.example.com`), the name of a
 * target file (`staging` is `staging.yml` in the suite's targets directory), or the path of
 * one (a value ending in `.yml`). A target file holds the origin, the NAME of the
 * environment variable carrying the login key, and the facts the stack cannot report about
 * itself.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

import { parse } from 'yaml';

import { DECLARED_NEEDS } from './needs.js';

/** One running stack and the facts its target names. */
export interface Target {
  /** The stack's origin, without a trailing slash. */
  url: string;
  /** The login key, read from the environment variable the target names. */
  key: string | undefined;
  /** The name of that environment variable. */
  keyEnv: string;
  /** The declared facts (`provides`). */
  provides: readonly string[];
}

const DEFAULT_KEY_ENV = 'TAI_E2E_KEY';
const TARGET_FILE_KEYS: readonly string[] = ['url', 'key_env', 'provides'];

function parseOrigin(value: string, source: string): string {
  const trimmed = value.trim().replace(/\/+$/, '');
  const parsed = URL.canParse(trimmed) ? new URL(trimmed) : undefined;
  const bare =
    parsed !== undefined &&
    (parsed.protocol === 'http:' || parsed.protocol === 'https:') &&
    parsed.pathname === '/' &&
    parsed.search === '' &&
    parsed.hash === '' &&
    parsed.username === '' &&
    parsed.password === '';
  if (!bare) {
    throw new Error(`${source}: expected an http(s) origin like https://host:port, got "${value}"`);
  }
  return trimmed;
}

function target(url: string, keyEnv: string, provides: readonly string[]): Target {
  const key = process.env[keyEnv];
  // An empty variable holds no key: the stack is reached without one.
  return { url, key: key === '' ? undefined : key, keyEnv, provides };
}

function readKeyEnv(value: unknown, path: string): string {
  if (value === undefined || value === null) return DEFAULT_KEY_ENV;
  if (typeof value !== 'string' || value === '') {
    throw new Error(`${path}: \`key_env\` is the name of an environment variable`);
  }
  return value;
}

function readProvides(value: unknown, path: string): string[] {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value)) throw new Error(`${path}: \`provides\` is a list`);
  const facts = value.map(String);
  const unknown = facts.filter((fact) => !DECLARED_NEEDS.has(fact));
  if (unknown.length > 0) {
    throw new Error(
      `${path}: \`provides\` lists unknown fact(s) ${unknown.join(', ')}; a target can declare ${[...DECLARED_NEEDS.keys()].join(', ')}`,
    );
  }
  return facts;
}

function readTargetFile(path: string): Target {
  let text: string;
  try {
    text = readFileSync(path, 'utf8');
  } catch (cause) {
    throw new Error(`TAI_E2E_TARGET: cannot read the target file ${path}`, { cause });
  }
  const document: unknown = parse(text);
  if (typeof document !== 'object' || document === null || !('url' in document)) {
    throw new Error(`${path}: a target file is a mapping with a \`url\``);
  }
  const fields = document as Record<string, unknown>;
  const unknown = Object.keys(fields).filter((key) => !TARGET_FILE_KEYS.includes(key));
  if (unknown.length > 0) throw new Error(`${path}: unknown key(s) ${unknown.join(', ')}`);
  return target(
    parseOrigin(String(fields.url), path),
    readKeyEnv(fields.key_env, path),
    readProvides(fields.provides, path),
  );
}

/**
 * The target `TAI_E2E_TARGET` names, or `undefined` when it is unset or empty and the suite
 * builds its own stack. `targetsDir` is the directory of the suite's target files.
 */
export function resolveTarget(targetsDir: string): Target | undefined {
  const value = process.env.TAI_E2E_TARGET?.trim();
  if (!value) return undefined;
  if (/^https?:\/\//.test(value)) {
    return target(parseOrigin(value, 'TAI_E2E_TARGET'), DEFAULT_KEY_ENV, []);
  }
  return readTargetFile(value.endsWith('.yml') ? value : join(targetsDir, `${value}.yml`));
}
