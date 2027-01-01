import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { expect, test } from '@playwright/test';
import { resolveTarget, type Target } from '@tai42/e2e-playwright-target';

const before = { ...process.env };

let targetsDir: string;

/** Sets the variables a target is read from to `values`, each unset where not given. */
function setEnvironment(values: NodeJS.ProcessEnv): void {
  delete process.env.TAI_E2E_TARGET;
  delete process.env.TAI_E2E_KEY;
  delete process.env.STACK_KEY;
  Object.assign(process.env, values);
}

/** The target of a file holding `text`, named by its name. */
function targetOf(text: string, values: { STACK_KEY?: string } = {}): Target | undefined {
  writeFileSync(join(targetsDir, 'staging.yml'), text);
  setEnvironment({ TAI_E2E_TARGET: 'staging', ...values });
  return resolveTarget(targetsDir);
}

test.beforeEach(() => {
  targetsDir = mkdtempSync(join(tmpdir(), 'targets-'));
});

test.afterEach(() => {
  rmSync(targetsDir, { recursive: true, force: true });
  setEnvironment(before);
});

test('unset or empty, there is no target', () => {
  setEnvironment({});
  expect(resolveTarget(targetsDir)).toBeUndefined();
  setEnvironment({ TAI_E2E_TARGET: ' ' });
  expect(resolveTarget(targetsDir)).toBeUndefined();
});

test('a bare origin is a target with the default key variable and no declared fact', () => {
  setEnvironment({ TAI_E2E_TARGET: 'https://stack.example.com/', TAI_E2E_KEY: 'sk-test' });
  expect(resolveTarget(targetsDir)).toEqual({
    url: 'https://stack.example.com',
    key: 'sk-test',
    keyEnv: 'TAI_E2E_KEY',
    provides: [],
  });
});

test('an empty key variable holds no key', () => {
  setEnvironment({ TAI_E2E_TARGET: 'https://stack.example.com', TAI_E2E_KEY: '' });
  expect(resolveTarget(targetsDir)?.key).toBeUndefined();
});

test('a name reads that file in the targets directory', () => {
  const text =
    'url: https://stack.example.com\nkey_env: STACK_KEY\nprovides: [mutable, package-runners]\n';
  expect(targetOf(text, { STACK_KEY: 'sk-test' })).toEqual({
    url: 'https://stack.example.com',
    key: 'sk-test',
    keyEnv: 'STACK_KEY',
    provides: ['mutable', 'package-runners'],
  });
});

test('a value ending in .yml is a path', () => {
  const path = join(targetsDir, 'elsewhere.yml');
  writeFileSync(path, 'url: http://127.0.0.1:8000\n');
  setEnvironment({ TAI_E2E_TARGET: path });
  expect(resolveTarget('/nonexistent')).toMatchObject({
    url: 'http://127.0.0.1:8000',
    keyEnv: 'TAI_E2E_KEY',
  });
});

test('a name with no file is refused, naming the path', () => {
  setEnvironment({ TAI_E2E_TARGET: 'nonesuch' });
  expect(() => resolveTarget(targetsDir)).toThrow(
    `cannot read the target file ${join(targetsDir, 'nonesuch.yml')}`,
  );
});

for (const value of [
  'https://stack.example.com/path',
  'https://alice:secret@stack.example.com',
  'https://',
]) {
  test(`"${value}" is no origin`, () => {
    setEnvironment({ TAI_E2E_TARGET: value });
    expect(() => resolveTarget(targetsDir)).toThrow('expected an http(s) origin');
  });
}

const REFUSED: readonly (readonly [string, string, string])[] = [
  ['a file with no url', 'provides: [mutable]\n', 'a mapping with a `url`'],
  ['an unknown key', 'url: http://a.example\nkey: sk-test\n', 'unknown key(s) key'],
  [
    'provides that is no list',
    'url: http://a.example\nprovides: mutable\n',
    '`provides` is a list',
  ],
  ['an unknown fact', 'url: http://a.example\nprovides: [store]\n', 'unknown fact(s) store'],
  [
    'a key_env that is no name',
    'url: http://a.example\nkey_env: [STACK_KEY]\n',
    '`key_env` is the name',
  ],
];
for (const [what, text, message] of REFUSED) {
  test(`${what} is refused`, () => {
    expect(() => targetOf(text)).toThrow(message);
  });
}
