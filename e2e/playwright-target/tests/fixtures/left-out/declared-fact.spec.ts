import { test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { passes } from './passes.js';

test.describe('', { tag: needs('mutable') }, () => {
  test('provided', passes);
});
