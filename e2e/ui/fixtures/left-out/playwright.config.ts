import { defineConfig } from '@playwright/test';

/** A spec set the left-out reporter selects from, in two projects. */
export default defineConfig({
  testDir: '.',
  projects: [{ name: 'first' }, { name: 'second' }],
  reporter: [['list'], ['../../left-out-reporter.ts'], ['junit']],
});
