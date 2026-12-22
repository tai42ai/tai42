import { defineConfig } from '@playwright/test';

/** The package's own tests. They drive no browser and read the built package through its exports. */
export default defineConfig({
  testDir: './tests',
  testIgnore: '**/fixtures/**',
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [['github'], ['list']] : 'list',
});
