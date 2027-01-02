/**
 * What the public page's manifest states of the plugin and its files: the plugin's name, which
 * the Studio bundle's states too, its version and the integrity of every emitted file.
 */
import { createHash } from 'node:crypto';
import { readdirSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const pyprojectFile = resolve(dirname(fileURLToPath(import.meta.url)), '..', 'pyproject.toml');

/** MUST equal the Python package name: each manifest is read from inside that package, and its
 * reader refuses another name. */
export const PACKAGE_NAME = 'tai42_channel_web';

/** Read the plugin's own version from its pyproject, so pyproject stays the single version
 * source and no manifest can drift from the Python package. */
export function readPluginVersion() {
  const version = /^version\s*=\s*"([^"]+)"/m.exec(readFileSync(pyprojectFile, 'utf8'))?.[1];
  if (version === undefined) {
    throw new Error('could not read version from pyproject.toml');
  }
  return version;
}

/**
 * The sha384 integrity of every file in `outDir`, by name, but the manifest's own.
 *
 * @param {string} outDir
 * @param {string} manifestFilename
 * @returns {Record<string, string>}
 */
export function integrityOf(outDir, manifestFilename) {
  return Object.fromEntries(
    readdirSync(outDir)
      .filter((name) => name !== manifestFilename)
      .map((name) => {
        const digest = createHash('sha384').update(readFileSync(resolve(outDir, name)));
        return [name, `sha384-${digest.digest('base64')}`];
      }),
  );
}
