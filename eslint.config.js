import lint from '@tai42/lint/eslint';

const root = import.meta.dirname;

export default [
  ...lint(root),
  // Install roots with a configuration of their own.
  { basePath: root, ignores: ['plugins/channel-web', 'e2e', 'scripts/release-please'] },
  // ESLint reads no .gitignore, and installed Python packages carry JavaScript.
  { basePath: root, ignores: ['.venv', '.cache'] },
];
