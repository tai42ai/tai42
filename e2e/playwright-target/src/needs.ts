/**
 * What a test needs from the stack it drives, declared as the tags of a `test.describe`.
 *
 * The vocabulary has three classes, decided by the word before the first `:`:
 * - reported — `kind:<kind>` (that kind is on), `kind:<kind>:<name>` (and `<name>` appears
 *   in its plugin or detail) and `off:<kind>` (that kind is off), read from the stack;
 * - declared — {@link DECLARED_NEEDS}, true only when the target file lists it under
 *   `provides`;
 * - built — {@link BUILT_NEEDS}, which only a stack the run builds itself has. A qualifier
 *   after `:` is free text for the reader (`helper:llm`).
 */

/** Facts a target file may list under `provides`. */
export const DECLARED_NEEDS: ReadonlyMap<string, string> = new Map([
  ['probe-tools', 'the e2e probe tools are loaded in the stack'],
  ['mutable', 'tests may change stack-wide state'],
  [
    'package-runners',
    "the stack's servers can launch `uvx` and `npx` packages from the public package indexes",
  ],
]);

/** Needs only a stack the run builds itself can meet. */
export const BUILT_NEEDS: ReadonlyMap<string, string> = new Map([
  ['process', "control of the stack's processes"],
  ['store', "direct access to the stack's Redis or Postgres"],
  ['files', "the stack's files on disk"],
  ['helper', 'a local helper service the test controls'],
  ['setting', 'a specific setting of the stack'],
  ['topology', 'a specific process topology'],
  ['cli', 'the CLI run beside the stack'],
  ['metrics', 'the standalone metrics process'],
  ['second-stack', 'a second stack'],
  ['fixture-page', "the suite's own fixture page"],
  ['no-stack', 'no running stack at all'],
]);

/** The tag of every test that declares its needs. */
const DECLARED_TAG = '@needs';
/** The prefix of the tag naming one need. */
const NEED_TAG_PREFIX = '@need:';

/** A need split at its first two colons: `kind:<kind>:<name>`, where `<name>` may hold more. */
export function splitNeed(need: string): { head: string; kind: string; name: string } {
  const [head = '', kind = '', ...rest] = need.split(':');
  return { head, kind, name: rest.join(':') };
}

function isKnown(need: string): boolean {
  const { head, kind, name } = splitNeed(need);
  if (head === 'kind') return kind !== '';
  if (head === 'off') return kind !== '' && name === '';
  return DECLARED_NEEDS.has(need) || BUILT_NEEDS.has(head);
}

/** The tags declaring what the tests of a `test.describe` need from the stack. */
export function needs(...list: string[]): string[] {
  const unknown = list.filter((need) => !isKnown(need));
  if (unknown.length > 0) {
    throw new Error(
      `unknown need(s) ${unknown.join(', ')}; a need is kind:<kind>[:<name>], off:<kind>, one of ${[...DECLARED_NEEDS.keys()].join(', ')}, or one of ${[...BUILT_NEEDS.keys()].join(', ')} (optionally :<detail>)`,
    );
  }
  return [DECLARED_TAG, ...list.map((need) => `${NEED_TAG_PREFIX}${need}`)];
}

/** The needs a test's tags declare, or `undefined` when it declares none. */
export function declaredNeeds(tags: readonly string[]): string[] | undefined {
  if (!tags.includes(DECLARED_TAG)) return undefined;
  return tags
    .filter((tag) => tag.startsWith(NEED_TAG_PREFIX))
    .map((tag) => tag.slice(NEED_TAG_PREFIX.length));
}
