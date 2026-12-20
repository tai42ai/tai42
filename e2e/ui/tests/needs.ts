/**
 * What a spec needs from the stack it drives.
 *
 * Every spec imports `test` from here and declares its needs as the tags of a
 * `test.describe`: the whole file in an untitled one, which leaves the test titles as
 * written — `test.describe('', { tag: needs('kind:storage', 'mutable') }, () => { … })` —
 * and a group that needs more declares what it adds in its own: a test needs what every
 * declaration around it names. A spec with nothing beyond the page and the login key
 * declares `needs()`. Against a target (`TAI_E2E_TARGET`) the config's `grep`/`grepInvert`
 * leave out of the run each test under a declaration the target does not meet, and each
 * test under none, as built-stack only; the main process states each unmet reason once.
 *
 * The vocabulary has three classes, decided by the word before the first `:`:
 * - reported — `kind:<kind>` (that kind is on) and `kind:<kind>:<name>` (and `<name>`
 *   appears in its plugin or detail), read from the target's `/api/system/kinds`;
 * - declared — `probe-tools`, `mutable`, `package-runners`: true only when the target
 *   file lists it under `provides`;
 * - built — `process`, `store`, `files`, `helper`, `setting`, `topology`, `cli`,
 *   `metrics`, `second-stack`, `fixture-page`, `no-stack`: only a stack the run builds
 *   itself has it, so such a test never runs against a target. A qualifier after `:` is
 *   free text for the reader (`helper:llm`, `setting:ACCESS_CONTROL_ENABLE=false`).
 */
import { test as base } from '@playwright/test';

import { repeatableReads } from './helpers';
import {
  BUILT_NEEDS,
  DECLARED_NEEDS,
  inWorker,
  TARGET,
  targetKinds,
  type Kinds,
  type Target,
} from './target';

/** The tag of every test that declares its needs. */
export const DECLARED_TAG = '@needs';
/** The tag of a test the target cannot serve. */
export const LEFT_OUT_TAG = '@left-out';

function checkNeeds(list: readonly string[]): void {
  const unknown = list.filter((need) => {
    const [head, ...rest] = need.split(':');
    if (head === 'kind') return rest.join(':') === '';
    return !(need in DECLARED_NEEDS) && !(head in BUILT_NEEDS);
  });
  if (unknown.length > 0) {
    throw new Error(
      `unknown need(s) ${unknown.join(', ')}; a need is kind:<kind>[:<name>], one of ${Object.keys(DECLARED_NEEDS).join(', ')}, or one of ${Object.keys(BUILT_NEEDS).join(', ')} (optionally :<detail>)`,
    );
  }
}

/** Why a test with these needs cannot run against `target`, or `undefined` when it can. */
function unmet(target: Target, kinds: Kinds, list: readonly string[]): string | undefined {
  for (const need of list) {
    const [head, kind = '', ...rest] = need.split(':');
    const name = rest.join(':');
    if (head in BUILT_NEEDS) {
      return `needs ${need} (${BUILT_NEEDS[head]}): only a stack this run builds has it`;
    }
    if (need in DECLARED_NEEDS) {
      if (!target.provides.includes(need)) {
        return `target does not provide ${need} (${DECLARED_NEEDS[need]})`;
      }
      continue;
    }
    if (!(kind in kinds)) return `target reports kind ${kind} off`;
    if (name && !kinds[kind].includes(name.toLowerCase())) {
      return `target's ${kind} does not name ${name}`;
    }
  }
  return undefined;
}

const stated = new Set<string>();

/** States a left-out reason once per run: in the main process, the first time it is met. */
function stateLeftOut(target: Target, reason: string): void {
  if (inWorker() || stated.has(reason)) return;
  stated.add(reason);
  console.log(`left out against the e2e target ${target.url}: ${reason}`);
}

/** The tags declaring what the tests of a `test.describe` need from the stack. */
export function needs(...list: string[]): string[] {
  checkNeeds(list);
  const tags = [DECLARED_TAG, ...list.map((need) => `@need:${need}`)];
  if (TARGET === undefined) return tags;
  const reason = unmet(TARGET, targetKinds(TARGET), list);
  if (reason === undefined) return tags;
  stateLeftOut(TARGET, reason);
  return [...tags, LEFT_OUT_TAG];
}

/** Every spec's `request` sends its reads through the stale-connection resend seam. */
export const test = base.extend({
  request: async ({ request }, use) => {
    await use(repeatableReads(request));
  },
});
