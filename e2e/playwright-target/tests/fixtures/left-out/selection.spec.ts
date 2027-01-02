import { test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { passes } from './passes.js';

test.describe('', { tag: needs('kind:storage') }, () => {
  test('met', passes);
  test.describe('', { tag: needs('kind:storage:LOCAL', 'off:accounts') }, () => {
    test('met by name and by a kind off', passes);
  });
  test.describe('', { tag: needs('mutable') }, () => {
    test('undeclared fact', passes);
  });
  test.describe('', { tag: needs('kind:accounts') }, () => {
    test('kind off', passes);
  });
});

test.describe('', { tag: needs('off:storage') }, () => {
  test('kind on', passes);
});

test.describe('', { tag: needs('kind:storage:remote') }, () => {
  test('kind under another name', passes);
});

test.describe('', { tag: needs('process') }, () => {
  test('built only', passes);
});

test('undeclared', passes);
