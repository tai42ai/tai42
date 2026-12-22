// The files a commit changes, whole.
//
// GitHub's commit API lists at most 3,000 files of a commit and gives no error
// past that, so release-please would not release a package whose files are all
// beyond them. Such a commit's list is read from the checkout instead.

const {execFile} = require('node:child_process');
const {promisify} = require('node:util');

const run = promisify(execFile);

// The most files GitHub lists for one commit.
const GITHUB_FILE_LIMIT = 3000;

async function git(checkout, ...args) {
  const {stdout} = await run('git', args, {cwd: checkout, maxBuffer: 100 * 1024 * 1024});
  return stdout;
}

// The files `sha` changes against its first parent, as GitHub lists them.
async function filesInCheckout(checkout, sha) {
  // Git shows a shallow clone's oldest commit as adding the whole tree.
  if ((await git(checkout, 'rev-parse', '--is-shallow-repository')).trim() !== 'false') {
    throw new Error(
      `commit ${sha} changes ${GITHUB_FILE_LIMIT} files or more, which GitHub does not list whole; ` +
        `reading them needs a checkout with its whole history, and ${checkout} is shallow`,
    );
  }
  const names = await git(checkout, 'log', '-1', '--first-parent', '-m', '--format=', '--name-only', '-z', sha, '--');
  return names.split('\0').filter(Boolean);
}

// Makes a release-please GitHub client list every file of a commit, reading a
// commit at GitHub's limit from `checkout`. Returns the client.
function completeCommitFiles(github, checkout) {
  const listedByGitHub = github.getCommitFiles;
  github.getCommitFiles = async sha => {
    const files = await listedByGitHub(sha);
    return files.length < GITHUB_FILE_LIMIT ? files : filesInCheckout(checkout, sha);
  };
  return github;
}

module.exports = {completeCommitFiles};
