import { test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

test.describe('', { tag: needs('mutable') }, () => {
  test('provided', () => {});
});
