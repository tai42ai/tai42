// The options of release-please's GitHub client, read from what GitHub's own names and URLs look like.

/**
 * The two parts of an `owner/name` repository; `undefined` where it is not of that form.
 *
 * @param {string} repository
 */
export function repositoryParts(repository) {
  const [owner, repo, ...rest] = repository.split('/');
  return owner && repo && !rest.length ? { owner, repo } : undefined;
}

/**
 * The GraphQL URL as release-please takes it: it appends /graphql itself.
 *
 * @param {string | undefined} url
 */
export function graphqlBase(url) {
  return url ? url.replace(/\/graphql$/, '') : undefined;
}
