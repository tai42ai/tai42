import { test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

test.describe('', { tag: needs('kind:storage') }, () => {
  test('met', () => {});
  test.describe('', { tag: needs('kind:storage:LOCAL', 'off:accounts') }, () => {
    test('met by name and by a kind off', () => {});
  });
  test.describe('', { tag: needs('mutable') }, () => {
    test('undeclared fact', () => {});
  });
  test.describe('', { tag: needs('kind:accounts') }, () => {
    test('kind off', () => {});
  });
});

test.describe('', { tag: needs('off:storage') }, () => {
  test('kind on', () => {});
});

test.describe('', { tag: needs('kind:storage:remote') }, () => {
  test('kind under another name', () => {});
});

test.describe('', { tag: needs('process') }, () => {
  test('built only', () => {});
});

test('undeclared', () => {});
