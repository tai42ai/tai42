import { fileURLToPath } from 'node:url';

import { defineConfig } from '@playwright/test';

/** A spec set the left-out reporter selects from, in two projects. */
export default defineConfig({
  testDir: '.',
  projects: [{ name: 'first' }, { name: 'second' }],
  reporter: [
    ['list'],
    [
      fileURLToPath(import.meta.resolve('@tai42/e2e-playwright-target/left-out-reporter')),
      { targetsDir: fileURLToPath(new URL('.', import.meta.url)) },
    ],
    ['junit'],
  ],
});
