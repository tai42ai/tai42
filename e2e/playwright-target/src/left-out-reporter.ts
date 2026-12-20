/**
 * Leaves out of the run the tests the e2e target cannot serve.
 *
 * With `TAI_E2E_TARGET` unset it does nothing. Against a target it asks the target which
 * kinds it has on, then, before any test runs, excludes each test whose declared needs the
 * target does not meet, and each test that declares none, as built-stack only. It prints
 * once, per reason, how many tests it left out; a test counts once per project it would
 * have run in. The selection holds only where this reporter is in the run's reporter list.
 */
import type { FullConfig, Reporter, Suite, TestRun } from '@playwright/test/reporter';

import { fetchKinds, type Kinds } from './kinds.js';
import { BUILT_NEEDS, DECLARED_NEEDS, declaredNeeds, splitNeed } from './needs.js';
import { resolveTarget, type Target } from './target.js';

const UNDECLARED = 'no needs declared: built-stack only';

/** Why `target` does not meet one need, or `undefined` when it does. */
function unmetNeed(target: Target, kinds: Kinds, need: string): string | undefined {
  const { head, kind, name } = splitNeed(need);
  const built = BUILT_NEEDS.get(head);
  if (built !== undefined) {
    return `needs ${need} (${built}): only a stack this run builds has it`;
  }
  const declared = DECLARED_NEEDS.get(need);
  if (declared !== undefined) {
    return target.provides.includes(need)
      ? undefined
      : `target does not provide ${need} (${declared})`;
  }
  const detail = kinds.get(kind);
  if (head === 'off') {
    return detail === undefined ? undefined : `target reports kind ${kind} on`;
  }
  if (detail === undefined) return `target reports kind ${kind} off`;
  return detail.includes(name.toLowerCase()) ? undefined : `target's ${kind} does not name ${name}`;
}

/** Why a test with these tags cannot run against `target`, or `undefined` when it can. */
function unmet(target: Target, kinds: Kinds, tags: readonly string[]): string | undefined {
  const declared = declaredNeeds(tags);
  if (declared === undefined) return UNDECLARED;
  for (const need of declared) {
    const reason = unmetNeed(target, kinds, need);
    if (reason !== undefined) return reason;
  }
  return undefined;
}

/** The reporter's options in the config's reporter list. */
export interface LeftOutReporterOptions {
  /** The directory of the suite's target files. */
  targetsDir: string;
}

export default class LeftOutReporter implements Reporter {
  readonly #targetsDir: string;

  constructor({ targetsDir }: LeftOutReporterOptions) {
    if (typeof targetsDir !== 'string' || targetsDir === '') {
      throw new Error('the left-out reporter needs its `targetsDir` option: the directory of the target files');
    }
    this.#targetsDir = targetsDir;
  }

  async preprocess({
    suite,
    testRun,
  }: {
    config: FullConfig;
    suite: Suite;
    testRun: TestRun;
  }): Promise<void> {
    const target = resolveTarget(this.#targetsDir);
    if (target === undefined) return;
    const kinds = await fetchKinds(target);
    const counts = new Map<string, number>();
    for (const test of suite.allTests()) {
      const reason = unmet(target, kinds, test.tags);
      if (reason === undefined) continue;
      testRun.exclude(test);
      counts.set(reason, (counts.get(reason) ?? 0) + 1);
    }
    if (counts.size === 0) return;
    console.log(`left out against the e2e target ${target.url}`);
    const byReason = [...counts].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
    for (const [reason, count] of byReason) {
      console.log(`${String(count)} ${count === 1 ? 'test' : 'tests'}: ${reason}`);
    }
  }

  printsToStdio(): boolean {
    return false;
  }
}
