import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const run = promisify(execFile);

/**
 * What git prints, run in `checkout`.
 *
 * @param {string} checkout
 * @param {string[]} args
 */
export async function git(checkout, ...args) {
  const { stdout } = await run('git', args, { cwd: checkout, maxBuffer: 100 * 1024 * 1024 });
  return stdout;
}
