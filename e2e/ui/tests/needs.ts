/**
 * What a spec needs from the stack it drives.
 *
 * Every spec imports `test` from here and declares its needs as the tags of a
 * `test.describe`: the whole file in an untitled one, which leaves the test titles as
 * written — `test.describe('', { tag: needs('kind:storage', 'mutable') }, () => { … })` —
 * and a group that needs more declares what it adds in its own: a test needs what every
 * declaration around it names. A spec with nothing beyond the page and the login key
 * declares `needs()`. Against a target (`TAI_E2E_TARGET`) the left-out reporter in the
 * config's reporter list reads these tags back and leaves out of the run each test the
 * target cannot serve.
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
import { BUILT_NEEDS, DECLARED_NEEDS } from './target';

/** The tag of every test that declares its needs. */
const DECLARED_TAG = '@needs';
/** The prefix of the tag naming one need. */
const NEED_TAG_PREFIX = '@need:';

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

/** The tags declaring what the tests of a `test.describe` need from the stack. */
export function needs(...list: string[]): string[] {
  checkNeeds(list);
  return [DECLARED_TAG, ...list.map((need) => `${NEED_TAG_PREFIX}${need}`)];
}

/** The needs a test's tags declare, or `undefined` when it declares none. */
export function declaredNeeds(tags: readonly string[]): string[] | undefined {
  if (!tags.includes(DECLARED_TAG)) return undefined;
  return tags
    .filter((tag) => tag.startsWith(NEED_TAG_PREFIX))
    .map((tag) => tag.slice(NEED_TAG_PREFIX.length));
}

/** Every spec's `request` sends its reads through the stale-connection resend seam. */
export const test = base.extend({
  request: async ({ request }, use) => {
    await use(repeatableReads(request));
  },
});
