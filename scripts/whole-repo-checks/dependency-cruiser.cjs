// The import rules between the TypeScript and JavaScript packages. Paths are relative to the repository root.

// A JSON list of the directory of every package of the tree, `.` for the files of no package.
const PACKAGES = JSON.parse(process.env.WEB_PACKAGES);

// The one package another may import, with the package that may: the browser suite runs on the published target.
const DEPENDENCIES = { 'e2e/ui': ['e2e/playwright-target'] };

const escaped = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

// The files of a package: all under its directory but those of a package inside it. For `.`, every file in no package
// but the libraries installed at the root, which are no files of the repository.
const filesOf = (directory) => {
  const under = directory === '.' ? '' : `${directory}/`;
  const inside = PACKAGES.filter((other) => other !== '.' && other !== directory && other.startsWith(under));
  const but = inside.map((other) => `(?!${escaped(other)}/)`).join('');
  return directory === '.' ? `^${but}(?!node_modules/)` : `^${but}${escaped(under)}`;
};

const apart = (directory) => {
  const mayImport = [directory, ...(DEPENDENCIES[directory] ?? [])];
  return {
    name: 'packages-apart',
    comment: 'Each package is installed and built without the others, and a file of no package without any.',
    severity: 'error',
    from: { path: filesOf(directory) },
    // Node's own modules and an import that leads to no file have a name where a file has its path.
    to: {
      path: PACKAGES.filter((other) => !mayImport.includes(other)).map(filesOf),
      dependencyTypesNot: ['core'],
      couldNotResolve: false,
    },
  };
};

module.exports = {
  forbidden: [
    {
      name: 'page-apart-from-studio',
      comment: 'The chat page and the Studio panels are two bundles, each built from its own sources.',
      severity: 'error',
      from: { path: '^plugins/channel-web/public-src/' },
      to: { path: '^plugins/channel-web/studio-src/' },
    },
    {
      name: 'studio-apart-from-page',
      comment: 'The chat page and the Studio panels are two bundles, each built from its own sources.',
      severity: 'error',
      from: { path: '^plugins/channel-web/studio-src/' },
      to: { path: '^plugins/channel-web/public-src/' },
    },
    ...PACKAGES.map(apart),
  ],
  options: {
    // The rules read direct imports alone, so no installed package is entered.
    doNotFollow: { path: 'node_modules' },
    tsPreCompilationDeps: true,
    // The one configuration that declares a path alias.
    tsConfig: { fileName: 'plugins/channel-web/tsconfig.json' },
  },
};
