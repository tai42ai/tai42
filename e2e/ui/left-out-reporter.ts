/**
 * Leaves out of the run the tests the e2e target cannot serve.
 *
 * With `TAI_E2E_TARGET` unset it does nothing. Against a target it asks the target which
 * kinds it has on, then, before any test runs, excludes each test whose declared needs
 * (`tests/needs.ts`) the target does not meet, and each test that declares none, as
 * built-stack only. It prints once, per reason, how many tests it left out; a test counts
 * once per project it would have run in. The selection holds only where this reporter is
 * in the run's reporter list.
 */
import type { FullConfig, Reporter, Suite, TestRun } from '@playwright/test/reporter';

import { declaredNeeds } from './tests/needs';
import { BUILT_NEEDS, DECLARED_NEEDS, fetchKinds, TARGET, type Kinds, type Target } from './tests/target';

const UNDECLARED = 'no needs declared: built-stack only';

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

export default class LeftOutReporter implements Reporter {
  async preprocess({ suite, testRun }: { config: FullConfig; suite: Suite; testRun: TestRun }): Promise<void> {
    if (TARGET === undefined) return;
    const kinds = await fetchKinds(TARGET);
    const counts = new Map<string, number>();
    for (const test of suite.allTests()) {
      const declared = declaredNeeds(test.tags);
      const reason = declared === undefined ? UNDECLARED : unmet(TARGET, kinds, declared);
      if (reason === undefined) continue;
      testRun.exclude(test);
      counts.set(reason, (counts.get(reason) ?? 0) + 1);
    }
    if (counts.size === 0) return;
    console.log(`left out against the e2e target ${TARGET.url}`);
    const byReason = [...counts].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
    for (const [reason, count] of byReason) {
      console.log(`${String(count)} ${count === 1 ? 'test' : 'tests'}: ${reason}`);
    }
  }

  printsToStdio(): boolean {
    return false;
  }
}
